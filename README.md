# claude-web-backup

A local, automatic nightly backup of Claude.ai projects and their conversations, so
web-side data is never the single point of failure.

Depends on [`claude-client`](https://github.com/guidodinello/claude-client) (a sibling
project, git dependency) for all Claude.ai API access — this project is just the
orchestration, config, and scheduling on top of it.

## What it reuses from claude-client

- `ClaudeClient.projects.pull_all(out_dir, prune=...)` — pulls every project across every
  chat-capable org on an account in one call. Per project it writes:
  `project.md` (name, description, instructions, memory, controls), `docs/` (one file per
  knowledge doc), `conversations/` (one file per conversation), `files/` (what was
  uploaded to the project). By default it **overwrites but never deletes** —
  accumulate-only. Pass `--prune` (see below) to also delete local files/directories removed
  on the web; the SDK does the deleting, tracked via a `.claude-pull-manifest.json` sidecar
  it writes alongside each pulled directory. All the multi-org scoping is handled inside the
  SDK; this project calls it once per account, then `ClaudeClient.projects.pull` once for each
  project that failed, and reads what they return.
- `ClaudeClient.conversations.pull_standalone(out_dir, prune=...)` — pulls every
  conversation that doesn't belong to any project, account-wide across every chat-capable
  org, into one flat `conversations/` directory per account. Same incremental/prune
  semantics as project conversations, sharing one manifest across orgs (conversation uuids
  are unique account-wide).
- `ClaudeClient.memory.pull(out_dir, prune=...)` — mirrors the per-entry memory files.

All three return what they could not save in `not_saved`, one entry per item with its kind,
id and reason. The backup's other failures are an error that stops a whole account, or the run
before it starts, and a snapshot that couldn't be made.

## Target layout

```
$CLAUDE_BACKUP_DIR/
  personal/
    .claude-pull-orgs.json   # which organization each project came from
    conversations/         # standalone (non-project) chats, one .md per conversation
      .claude-pull-orgs.json   # the same for these chats
      attachments/
        {conversation-uuid}/   # images uploaded to that chat (webp previews), linked from its .md
    {project-slug}/
      project.md          # title, description, instructions, memory, controls
      docs/                # knowledge files
      conversations/        # one .md per conversation in this project
        attachments/{conversation-uuid}/   # that conversation's images, same as above
      files/                # files uploaded to the project; only if it has any
        index.md            # every file's real name, with a link or a mark
        {file-uuid}-report.pdf                    # the original
        {file-uuid}-diagram.png.converted.webp    # a copy claude.ai converted
    memory/
      {org-uuid}/            # Claude.ai memory files, mirrored verbatim by their remote path
        profile.md, preferences.md, topics/, people/, areas/
        projects/{project-uuid}/index.md, overview.md, ...
  work/
    {project-slug}/ ...
```

Memory: Claude.ai moved memory to per-entry files (the Memory panel's list) on
2026-09-24. They're account-wide and path-addressed, so they're mirrored under
`memory/{org-uuid}/` by `client.memory.pull`, not inside each project dir. Project
entries keep the project uuid in their path. The `## Memory` section in each
`project.md` comes from the old single-blob endpoint; for migrated projects it's labelled
a frozen pre-migration snapshot. A memory file that fails to download, or whose path
claude-client rejects as unsafe, counts as a failure.

Note: a project literally named "Conversations" would slugify to `{project-slug}` =
`conversations`, colliding with the reserved account-level directory above (claude-client's
slug resolver has no reserved-name list). A known, accepted edge case — none of this
account's projects hit it — rather than something engineered around.

Images are claude-client's compressed webp previews (no endpoint for the original upload is
known). The per-conversation directory is keyed on the conversation uuid, so a renamed
conversation keeps its images and links. Each conversation's saved image paths are recorded
in its entry's `attachments` field in the conversations dir's `.claude-pull-manifest.json`.

`files/` holds what was uploaded to a project, which claude.ai keeps apart from its knowledge
docs. A PDF is the original; an image is a copy claude.ai converted, marked `.converted`,
because its original isn't offered. Some files, like spreadsheets, have no download at all:
they're only named in `index.md` as `[File not downloaded: …]`. That isn't a failure. The log
mentions them every night, the exit code and the notification never do. A file is never
rewritten, so git stores it once. `--prune` deletes there what's gone from the web.

`{account_slug}` comes from the `CLAUDE_BACKUP_TOKEN_<SLUG>` env var name (lowercased).
`{project-slug}` is the sanitized project name (`claude_client.render.slugify`), kept stable
across runs by uuid once a project has a manifest entry. A web-side project rename is
tracked correctly once pruning is enabled (see below); without `--prune` it orphans the old
local dir — harmless for a plain mirror, since the old copy is just stale, not lost.

History model: default is **accumulate-only** — nothing removed on the web is deleted
locally, so a plain run only ever grows the mirror. Pass `--prune`/`CLAUDE_BACKUP_PRUNE=1`
to make it a true mirror instead (see "Pruning" below). Every run is also committed to the
backup's own git history (see "Git-versioned history"), so even pruned files stay
recoverable.

## Installation

Needs Python 3.14, which uv downloads if it's missing, and uv 0.9.0 or later.

```bash
uv sync
```

## Configuration

Copy `env.backup.example` to `.env.backup` (already gitignored via the `.env*` rule) and
fill in real session tokens:

```
CLAUDE_BACKUP_TOKEN_PERSONAL=sk-ant-sid01-...
CLAUDE_BACKUP_TOKEN_WORK=sk-ant-sid01-...
CLAUDE_BACKUP_DIR=/home/guido/claude-backup
```

One `CLAUDE_BACKUP_TOKEN_<SLUG>` per account to back up — add or remove accounts by
adding/removing env vars, no code changes needed. `<SLUG>` can't be `docs`, `files`, `memory` or
`conversations`: a run with one of those saves nothing and says how to rename it. Tokens expire after some weeks; when
they do, the backup run fails loudly (see below) and you re-paste fresh tokens here.

Currently only the personal account is backed up — the work token is deliberately left
unset in `.env.backup`. Set it (and re-add the corresponding `<SLUG>` var) whenever work
backups are wanted; no code changes needed.

## Running manually

```bash
uv run claude-backup                # uses CLAUDE_BACKUP_DIR / ./claude-backup
uv run claude-backup --help
```

Exit code is non-zero if **anything** could not be saved: an account, a project, a single
chat, doc, image, project file or memory file, or the snapshot of all of it (see "Git-versioned
history"). With `--prune`, also if something couldn't be removed (see "Pruning"). A silent backup
is worse than none. A failed item or project never aborts the rest. An
expired token, a full disk or not being able to list the projects, the standalone chats or the
memory files stops that account, and the next one still runs. Failures are collected, logged at the end with their reason, and shown in one desktop
notification (`notify-send`), which has the first 10. They look like this:

```
personal/my-project: conversation plans-1a2b3c4d.md [<uuid>]: http (500)
mirror: the push failed or took too long, so the second copy is out of date
```

| Exit code | Meaning |
|---|---|
| 0 | Everything was saved |
| 80 | Something failed, and the notification was shown |
| Any other | Something failed, and `claude-backup` showed no notification: `notify-send` didn't work, or it didn't get that far |

Only one run at a time can work on a backup folder. A second one stops before it writes anything,
says so and fails. That includes the nightly run if a manual one is still going at 23:30: start
the service again when the manual one ends. A crash or a power cut never leaves the folder locked.

**What was saved is committed anyway**, as a partial snapshot (see "Git-versioned history").
To look at the files before anything commits them, add `--no-commit`. A manual run without
failures doesn't commit unless you add `--commit`, like the nightly one does. A run with `--out`
never commits.

An item that failed keeps its previous local copy and is tried again on the next run, so one
that fails permanently fails every nightly run until it succeeds or is gone from the web. A
failed image doesn't cost its conversation, which is written with an
`[Image not downloaded: …]` placeholder. What `--prune` couldn't remove is different: part of it
may be gone already.

If a whole project failed, or its `project.md`, that project is pulled once more on its own,
10 seconds later. Nothing else is asked for again. The second result counts, unless that pull
stops with an error: then the first one stands. A single failed chat or doc doesn't trigger any
of this: it waits for the next run.

An answer from claude.ai without its main field, like a listing that isn't a list or a chat
without its messages, is a failure too, not an empty result: the old copy stays.

Not failures: parts of a chat the client can't show, and project files without a download.
Each has a mark on disk and a line in the log, and the run still exits 0.

So does a chat that claude.ai sent with a part missing. It's saved with a `[Not shown: …]` mark
and fetched again every night until it comes whole. In the log that's an
`Incomplete or out of place: <file> …` line for the same chat night after night. What was
fetched replaces the copy on disk, even a fuller one, so text that went missing is then only in
git: `git -C "${CLAUDE_BACKUP_DIR:?}" log -p -- <path of the chat>`.

A transient network error (DNS not resolving, connection refused, timeout — e.g. the
nightly timer firing right as the machine wakes up, before Wi-Fi has actually come up) is
retried with exponential backoff (4 attempts, starting at 5s) before being counted as a
failure, when it would stop the whole account: in the pull of all projects, of the standalone
chats or of the memory files, where an HTTP error answer is retried the same way. One that only
costs an item isn't retried until the next run. Neither is an expired/invalid session token: no
amount of waiting fixes that. Of an account's retried projects, only the first waits like that,
and only for a network error: an error answer, like a 404 or a 500, gets one attempt.

### What counts as a backup folder

The commit takes everything in the backup folder, so a run first checks that it is one. It is if:

- there is nothing in it but a `.git` and empty folders, as before a first run; or
- one of its direct subfolders has claude-client's records (`.claude-pull-manifest.json` or
  `.claude-pull-orgs.json`), as every account's folder does. Subfolders called `docs`, `files`, `conversations` or `memory` don't
  count, so that a folder inside a backup isn't taken for one.

Otherwise nothing is pulled, written or committed, and the run fails saying that the folder has
other things in it and no earlier backup. The log has its path. A run with `--no-commit` is
refused too; one with `--out` isn't, because it never commits.

A real backup is only refused if the records of every account were deleted by hand. Git has them:

```bash
git -C "${CLAUDE_BACKUP_DIR:?}" checkout -- '*/.claude-pull*'
```

A run that is killed can leave a half written file behind (`.claude-pull.part` or
`.claude-pull-manifest.json.tmp`). The next run that may commit deletes them before it pulls, so
they don't get into the history, and logs how many. A run with `--no-commit` or `--out` leaves
them.

### Skipped organizations

An account's organizations share its folders. One that claude.ai sends without its
`capabilities`, or without chat after it was backed up, is skipped as a whole: nothing of it is
asked for or deleted, also with `--prune`, and the run fails with one line for it:

```
personal: organization <org-id>: malformed (capabilities)
personal: organization <org-id>: listing gone (no chat)
```

For the first one, wait a night. The second one comes back every night for as long as
claude.ai answers that way. Many organizations never have chat, so one without it is only
reported if `.claude-pull-orgs.json` or `memory/` shows it was backed up before. If no
organization with chat is left, the run fails saying that the account has none, naming the
ones it couldn't read, sometimes with an organization line next to it, and nothing of the
account changes.

If an organization lost chat for good, this stops its report (only the `no chat` one). It
takes that organization out of both `.claude-pull-orgs.json` files and removes its memory
folder, so the others stay remembered. Run it from the checkout, while no backup is running:

```bash
ORG_ID=...   # from the notification
account="${CLAUDE_BACKUP_DIR:?}/personal"   # the account it names
uv run python -c '
import json, pathlib, sys
org, account = sys.argv[1], pathlib.Path(sys.argv[2])
paths = [account / folder / ".claude-pull-orgs.json" for folder in (".", "conversations")]
records = {path: json.loads(path.read_bytes()) for path in paths if path.is_file()}
if not any(org in record for record in records.values()):
    sys.exit(f"{org} is in neither file: nothing changed")
for path, record in records.items():
    if record.pop(org, None) is not None:
        new = path.with_name(path.name + ".new")
        new.write_text(json.dumps(record, indent=2, sort_keys=True))
        new.replace(path)
' "${ORG_ID:?}" "$account"
rm -r "$account/memory/${ORG_ID:?}"   # skip it if there's no such folder
```

`is in neither file` with the right id means that only the memory folder remembers it: then the
`rm` is all it takes.

Its projects and chats stay, and the log keeps saying `Keeping … item(s)` about them. That
lasts as long as claude.ai still lists the organization: once it's gone from that list,
`--prune` deletes them like anything else gone from the web. Git has them, and the memory files.

## Pruning

Off by default. Enable it with `--prune`, or by setting `CLAUDE_BACKUP_PRUNE=1` in
`.env.backup`, which the nightly systemd run reads via `EnvironmentFile`. Either one threads
`prune=True` into `pull_all`, `pull_standalone` and `memory.pull`. claude-client deletes local
docs/conversations/project-dirs (and standalone conversations and memory files) removed on the
web, tracked via its own `.claude-pull-manifest.json` manifests. A project whose own pull fails
that run is never pruned, even with this on — its manifest entry is carried forward unchanged.

**Gotcha: the first `--prune` run only seeds manifests, it doesn't delete anything.**
claude-client's prune only removes entries that were in a *previous* manifest; a mirror with
no manifests yet (e.g. this repo's history before this feature) has nothing to diff against.
That first run is harmless and necessary — after it, `--prune` prunes going forward.

**What `--prune` can't remove is a failure.** That's the folder of a gone project, or of a gone
chat's images, usually because of its permissions. What can be deleted of a project's folder is.
The run fails with one line for it, ending in `folder not removed` or `images not removed`, every
night until the folder can be removed: give yourself write access to it and the folders in it, or
delete it by hand. A link in place of such a folder is never followed or deleted, so delete the
link by hand. A single gone file that can't be deleted costs more: it fails its whole project, or
the account for a standalone chat or a memory file, and what the pull would do after it is skipped.

**Gotcha: `--prune` can leave files behind.** It only deletes what the previous manifest lists
and the web no longer has. For a gone project, or a gone chat's images, that's the whole folder.
A leftover anywhere else that no manifest knows stays until you delete it by hand. That happens
when:

- the file was there before the first manifest;
- a manifest is deleted, or is corrupt (claude-client renames it to `.corrupt` and starts over);
- a doc or chat was renamed on the web, and a run without `--prune` pulled it;
- a claude-client older than `b06160b` couldn't fully delete a gone project's folder;
- the account has a skipped organization, even one that never had chat, and
  `.claude-pull-orgs.json` doesn't say which organization the item came from. That's so for
  anything deleted on the web before the first run that wrote that file. The log says
  `Keeping … item(s)`.

**Gotcha: the first run after updating from a claude-client older than `be702f7` fetches every
chat once and makes one large commit.** Older versions left content out of the chats (pasted
texts, tool results) and didn't save `files/`. That run is slow, rewrites only the files that
gain content, and adds the project files. A chat that fails in it is tried again the next
night. **Don't go back to a client older than `be702f7` on that mirror:** it takes the new
manifests for corrupt, fetches everything again and writes the chats without the new content.

**Gotcha: the first run after updating from claude-client `be702f7` fetches every chat once
more.** It's slow. Its commit changes the conversation manifests and adds the
`.claude-pull-orgs.json` files. A chat's `.md` only changes if it was edited on the web, comes
with a part missing, or had been saved without its content.

**Gotcha: before going back to `be702f7`, turn pruning off** (remove `CLAUDE_BACKUP_PRUNE` from
`.env.backup`, and don't pass `--prune`). The files are fine for it, but it takes an
organization it can't see for a deleted one: with pruning on, it deletes that organization's
projects and chats, and the run still exits 0.

**There's no dry-run for `--prune`** — claude-client deletes internally and offers no
preview hook. Lean on git instead: run manually, inspect before the nightly run commits it
(`--no-commit`, because a run with failures commits what it saved):

```bash
uv run claude-backup --prune --no-commit
git -C "${CLAUDE_BACKUP_DIR:?}" status --short
git -C "${CLAUDE_BACKUP_DIR:?}" diff --stat
# looks wrong? undo before anything commits it:
git -C "${CLAUDE_BACKUP_DIR:?}" checkout -- . && git -C "${CLAUDE_BACKUP_DIR:?}" clean -fd
```

`:?` stops the command when `CLAUDE_BACKUP_DIR` isn't set in your shell. Without it, `git -C ""`
runs in the current folder, and the undo would throw away uncommitted work there.

Recovering something pruned in error, any time after it's committed:

```bash
git -C "${CLAUDE_BACKUP_DIR:?}" log --diff-filter=D --name-only   # find which commit deleted it
git -C "${CLAUDE_BACKUP_DIR:?}" show <commit>~1:<path>             # view its last content
git -C "${CLAUDE_BACKUP_DIR:?}" checkout <commit>~1 -- <path>      # restore it
```

## Scheduling — systemd user timer

Chosen over cron because `Persistent=true` reruns a backup that was missed while the
machine was off, and `journalctl` gives you a searchable log for free.

Unit files live in `systemd/` in this repo:

- `claude-backup.service` — oneshot, loads `.env.backup` and runs `uv run claude-backup
  --commit`. It's stopped after 6 hours, because a run that never ends would block every later
  night. However it ends, `scripts/notify-unreported.sh` runs last (`ExecStopPost`) and notifies
  what `claude-backup` couldn't: that it never started, that it was cut short, or that it failed
  and its own notification didn't work. That text is the same for all three and only points to
  the log. So if a night is killed after some items failed, for example during the push, you still
  get one notification, but the list of what failed is only in the log. Three things can't notify
  at all: a run while nobody is logged in to the desktop (the log and the failed service still
  show it), a power cut (the next run commits what it left on disk), and a checkout folder that
  is gone.
- `claude-backup.timer` — fires daily at 23:30, `Persistent=true`.

## Git-versioned history

The backup directory (`$CLAUDE_BACKUP_DIR`, default `./claude-backup`) is its own git
repository, nested inside this repo but ignored by it (`.gitignore` → `/claude-backup/`).
`scripts/commit-backup.sh`, which `claude-backup` calls at the end of a run, does `git add -A` and
commits, and initializes the repository on first run if it doesn't exist yet. A blank
`CLAUDE_BACKUP_DIR` counts as unset, and the script refuses to commit if the backup folder is this
repo's own checkout. What the history says about each night:

| Run | Commit |
|---|---|
| Good | `backup <date>`, also if nothing changed, so the history shows that it ran |
| Everything was pulled, but the mirror push failed | `backup <date>`: this history is complete, only the second copy isn't |
| Failed, but something changed on disk | `backup <date> (partial: N failure(s))` |
| Failed, and nothing changed (expired token, no network) | None: the log says no snapshot was made |

**How git is set up on the machine doesn't decide what the history holds.** The backup's git
ignores the machine's global and system settings and ignore files: a global ignore of `build/`
can't leave a project called "Build" out, line endings are stored as they are on disk, commits
aren't signed and global hooks don't run. (A git older than 2.32 still reads the global file, but
ignores its signing, ignore file and attributes file settings.) The backup folder's own
`.git/config`, hooks and `info/exclude` still apply, apart from those three settings, and so do
`.gitignore` and `.gitattributes` files inside it. Two things still come from the machine:

- who the commits are by (`user.*`, `author.*`, `committer.*`, also through `includeIf`);
- everything the push to the mirror uses, like `safe.directory` or credentials.

**If the commit fails, the night fails**, even if everything was pulled: with pruning on, the
history is what makes a deletion recoverable. The files stay on disk and the next commit includes
them. The reason is in the log. After a power cut it can be a leftover `.git/index.lock` in the
backup folder: every commit fails until you delete that file, which is safe if no git is running
there.

A night without a commit is therefore one that failed (nothing changed on disk, the commit itself
failed, or the run stopped before it) or one when the backup didn't run at all. A partial snapshot also picks up whatever an
earlier run left uncommitted, and so does a good one.

```bash
git -C "$CLAUDE_BACKUP_DIR" log --oneline        # daily snapshots
git -C "$CLAUDE_BACKUP_DIR" diff <commit>~1 <commit>   # what changed that night
git -C "$CLAUDE_BACKUP_DIR" fsck                 # sanity-check the repository
```

### Second copy on another disk (optional)

Set `CLAUDE_BACKUP_MIRROR` in `.env.backup` to a bare git repo on another disk (e.g. a USB
HDD), and `scripts/commit-backup.sh` pushes every snapshot there after committing, partial
ones included. When the disk isn't mounted the push is skipped with a log line, never an
error, and the next run pushes everything it missed, even if that run failed and changed
nothing. A push that was tried and failed is an error, and fails the night. So does one that
takes more than 30 minutes (`CLAUDE_BACKUP_PUSH_TIMEOUT` changes that, e.g. `2h`). The primary
backup stays on the local disk, so the timer never depends on the drive being plugged in and
there is only ever one history.

The script never creates the mirror (so an unmounted mountpoint can't silently turn into a
"mirror" on the local disk); create it once:

```bash
git clone --bare "$CLAUDE_BACKUP_DIR" /media/guido/<disk>/claude-backup.git
```

Restore from it with a plain `git clone`.

Install:

```bash
mkdir -p ~/.config/systemd/user
ln -s /home/guido/projects/claude-web-backup/systemd/claude-backup.service ~/.config/systemd/user/
ln -s /home/guido/projects/claude-web-backup/systemd/claude-backup.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now claude-backup.timer

# so the timer fires even when logged out:
loginctl enable-linger "$USER"
```

The unit files are links into this checkout, but systemd keeps using the version it has loaded.
After an update that changes one, or after going back to an older version, run
`systemctl --user daemon-reload`.

Check status:

```bash
systemctl --user list-timers claude-backup.timer
systemctl --user status claude-backup.service
journalctl --user -u claude-backup.service
```

Run it once immediately (without waiting for the timer):

```bash
systemctl --user start claude-backup.service
```

## Development

```bash
uv run ruff check --fix .   # lint
uv run pytest tests/ -v     # tests
```

`claude-client` and `logger` are git dependencies (see `[tool.uv.sources]` in
`pyproject.toml`), not local paths — a future CI workflow will need to resolve them the
same way it does on this machine, and GitHub Actions runners don't have the sibling repos
checked out. `uv.lock` pins the exact commit of each; `uv sync` alone won't pick up a new
commit on the sibling repo's tracked branch. Run `uv lock --upgrade-package claude-client
--upgrade-package logger` to re-resolve against their latest commits, then `uv sync`.

**Testing an unpushed change to a sibling repo.** There's no persistent local override —
`uv` only reads `[tool.uv.sources]` from `pyproject.toml`, and `sources` isn't a valid key
in `uv.toml` (verified: uv rejects it there as "only applicable in the context of a
project"). Push the sibling repo's change to a branch and point the source at that branch
instead (`{ git = "...", branch = "your-branch" }`), `uv sync`, test — then switch back to
`branch = "main"` once it merges. This is the safer default: it can be committed and shared
without breaking anyone else's `uv sync`.

For a quick local-only check, you can instead temporarily edit the source to a local path
(`{ path = "/home/guido/projects/claude-client" }`), `uv sync`, test — then revert to the
git source before committing. This re-introduces the machine-specific absolute path the
git-source migration removed, and nothing stops it from being committed by accident, so
prefer the branch-pin approach above unless you need a fast local iteration loop.

**Careful with `--upgrade-package`.** It pulls in whatever the sibling repo's tracked
branch currently has, which may be newer (or broken) relative to what this backup was
written against. `uv run` and the systemd service only pick up the new commit after a
sync, so a stale lockfile is the *safe* failure mode. If you upgrade, verify a manual
`uv run claude-backup` afterwards — don't let a fresh upgrade run silently into the
nightly timer without checking the logs.
