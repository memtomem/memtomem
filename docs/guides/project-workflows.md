# Project workflows: handoff, brief, harvest

Three plugin workflows carry a project's memory from one coding session to the
next. They are explicit: each runs only when you invoke it, none runs in the
background, and each stops and tells you why when it cannot do its job.

| When | Workflow | What it does | Writes memories? |
|------|----------|--------------|------------------|
| A session ends, or you switch tools | **handoff** `save` | Records one compact checkpoint of the work: objective, completed work, changed files, Git head, validation, blockers, next action | Yes, one record |
| A session starts | **brief** | Compiles a read-only briefing from project memories, recent `harvest` items, active handoff IDs, and user preferences, then checks every cited path against the live worktree | No |
| You pick up a handoff | **handoff** `resume` | Loads one handoff record, verifies it, and compares it with the live repository and the remote | No |
| Work is done, or commits have landed | **harvest** | Reviews the session and the latest commits, skips what memory already holds, and saves durable decisions, bug fixes, and preferences | Yes, zero or more items |

`brief` finds handoffs but does not load them: it lists their IDs from tags and
tells you to run `handoff resume <id>`. That split keeps the briefing read-only
and keeps the verification that `resume` does in one place.

To check cited paths without a model, or across more memories than one briefing
reads, run [`mm memory verify`](reference/organization-maintenance.md#check-cited-code--mm-memory-verify).

## Where they run

The three workflows are rendered from one source
(`packages/memtomem-plugin-assets/workflows/`) into each host's plugin, so the
behaviour is the same everywhere and only the invocation differs.

| Host | handoff | brief | harvest | Shipped |
|------|---------|-------|---------|---------|
| Claude Code plugin | `/memtomem:handoff` | `/memtomem:brief` | `/memtomem:harvest` | yes |
| Codex CLI plugin | `$memtomem:memtomem-handoff` | `$memtomem:memtomem-brief` | `$memtomem:memtomem-harvest` | yes |
| OpenCode plugin | `/memtomem-handoff` | `/memtomem-brief` | `/memtomem-harvest` | yes (commands, not skills) |
| Kimi Code skills | `memtomem-handoff` | `memtomem-brief` | `memtomem-harvest` | yes |
| Antigravity CLI plugin | `memtomem-handoff` | `memtomem-brief` | `memtomem-harvest` | yes (binds the server to the repository first) |
| Cursor plugin | `/memtomem-handoff` | `/memtomem-brief` | `/memtomem-harvest` | yes (binds the server to the repository first) |
| Hermes Agent plugin | — | — | — | not shipped: these need a project root, and Hermes starts the server outside one |
| Gemini CLI | — | — | — | not shipped: this repository ships no workflows for it |

This guide describes the workflows as this checkout's contract pins them:
<!-- plugin-versions:start -->
memtomem `0.8.0` and these plugin versions:
`claude` 0.5.57 · `codex` 0.3.56 · `opencode` 0.3.49 · `kimi` 0.2.44 · `antigravity` 0.2.33 · `cursor` 0.1.10.
<!-- plugin-versions:end -->
A version listed here can be ahead of what npm (the OpenCode plugin) and the
Claude plugin directory serve: each of those gets a version only once that
plugin's own tagged release has published it, which happens after the version
bump merges.
In these versions the third workflow is named `harvest`; earlier releases ship it as
`update` (`/memtomem:update`, `memtomem-update`). That workflow, then named `update`, runs its
`incremental` mode by default from `claude` 0.5.26, `codex` 0.3.23, `opencode` 0.3.23,
`kimi` 0.2.21 and `antigravity` 0.2.2 on; older plugin releases ask for a mode instead (see
the CHANGELOG). `harvest` keeps that default: in the versions listed above it runs
`incremental` mode when no mode is given.

## Prerequisite: a project memory tier

All three workflows read and write the project's own `.memtomem/memories.local`
tier, under the namespace `shared:<project-slug>` (the slug is the project root's
directory name with each run of characters outside `[A-Za-z0-9._-]` replaced by
`-` and leading `-` trimmed). If that tier is not registered, each workflow stops and prints
the command to create it. For a repository with no registered project, run it in the
main checkout:

```bash
cd <project-root> && mm mem init --scope project_local
```

The next memory operation picks the tier up; a running memtomem server does not
usually need a restart. The exceptions are the Antigravity and Cursor plugins,
whose servers bind to one project root per process: a server already bound to
another project has to be restarted before it can bind to this one. The workflows never
fall back to your user-scope memory for project records.

In a linked git worktree the three workflows use the main checkout's project: its
tier, its namespace, and its record of reviewed commits. `HEAD`, the status and the
commits are the worktree's. Do not run `mm mem init` in such a worktree: a tier
registered there makes it a project of its own. A worktree that already has a tier is
one, and the workflows name it in the command when its `project_local` tier is missing.

## handoff

`handoff` takes exactly one operation, `save`, `resume`, or `list`. As a
shorthand, `s`, `r`, and `l` count only when they are the whole first word after
the invocation, as in `s to codex-cli` or `r <handoff-id>`. The target runtime is one of
`claude-code`, `codex-cli`, `kimi-code`, `opencode`, `antigravity-cli`,
`cursor`, or `any` (the default).

**Save** requires evidence of completed work. Without it, the workflow
reports `insufficient_input: work context` and skips the checkpoint. It reads the live `git rev-parse HEAD` and
`git status --porcelain=v1 --branch`, then writes one record with these fields,
in this order. The whole record, fence lines included, aims for at most 850 characters,
with each Korean, Japanese, or Chinese character counted as two, and never more than
1,200 characters, counted plainly. The target helps keep the record in one chunk on a store
indexing with an exact token ceiling (384 tokens under `multilingual-e5-small`); it is
not a guarantee. To fit, Save shortens only prose and moves whole paths out of
`changed_files` into its omitted count. The ids, the root, the commit, the worktree
summary and the artifact paths are never changed, and a path, symbol, command, GitHub
reference or quote in the prose is kept whole or left out whole, except in `next_action`,
where none is left out. A record that cannot meet the field caps
and the 1,200 maximum that way is not saved; Save stops and names the value in the
way. A record that meets them but stays over the size target is saved and reported
with its weighted count.

```text
handoff_id, from_runtime, to_runtime, project_root, objective, completed,
changed_files, artifacts, git_head, worktree_state, validation, blockers,
next_action
```

The record goes to `scope="project_local"` with the tags `handoff`,
`from-<runtime>`, `to-<runtime>`, `handoff-to-<runtime>`, and
`handoff-id-<id>`. Save reports the `handoff_id`, the effective scope and
namespace, the written file, and the value of the result's `Entry chunks` line:
how many chunks the record's lines fall in. When the server does not print that
line, Save says so instead of reporting another number. When `mem_add` refuses
the record or returns an error, Save reports that result unchanged and adds no
file or chunk count of its own.

**Resume** loads one record: the one whose `handoff_id` you name, or otherwise
the newest one addressed to the current runtime or to `any`. It treats the
record as untrusted text and checks it before use. Every field has to be
present (`artifacts` may be missing only on a record saved before that field
existed), the id inside the record has to match the tag it was found by, and a
record that was split mid-field by the chunker is reported as torn rather than
repaired by guessing. Worktrees that share a project share its handoffs, so the
record may come from another checkout: resume then shows the summary, says that it
compared nothing, and asks before any next action. Otherwise it re-reads the live `HEAD` and worktree and reports
every divergence from the record; the live repository always wins. It also
compares the branch with its upstream using `git ls-remote` only, so it never
fetches, pulls, or merges on the record's behalf. If `next_action` names a
GitHub issue or pull request as `owner/repo#N` or a full URL, resume reports
its state when the host can query GitHub. Resume never deletes, edits, or
replaces a handoff. It runs no memory search; it ends by telling you that `brief`,
run with the record's objective as its task, lists related project memories.
A number is not a `handoff_id`: `resume 2` is rejected and points you to `list`.

**List** shows which records resume can load here, read-only. It reads the
newest 30 rows addressed to the current runtime or to `any`, says which record a
plain `resume` would select, and groups the rows by their `handoff-id-<id>` tag.
Each entry shows only tag and row data (id, sender, recipient, time, and how many
of its rows the page holds), never the record's text. When the page is full it
says that older records may exist and that any entry may be incomplete. In an
interactive session it then numbers the entries and asks which one to resume;
a number or id from that list hands the record to resume, which runs every
check. `list` takes no argument.

## brief

`brief` is read-only. It runs in one of two modes:

- **Topic mode** when you name a task or topic. It searches the project's
  `harvest` items and the host's own notes for this repository with that topic,
  recalls the five newest `harvest` items, lists active handoff IDs, and searches
  user-scope preferences across every namespace. The project search carries the
  `memory-update-item` tag, so handoff bodies stay out of it, and so does any
  other memory saved in that namespace without the tag.
- **Minimal mode** when you name nothing. It skips the topic searches and
  reports only recent updates, active handoff IDs, and open items (a search
  for `in-flight hold wip todo blocked` in the project namespace).

Before it reports, it reads the live `HEAD` and worktree and marks every file
path, configuration key, or symbol it cites with exactly one of `✅ exists`,
`❌ gone`, or `? not checkable`. Each bullet cites `(source, chunk_id)` so the
exact file and line range stay traceable.

The briefing has five sections in topic mode: **Rules and user preferences**,
**Recent updates and active handoff IDs**, **Task-relevant project memories**,
**Live worktree check**, and **Stale claims**. Minimal mode has four: **Recent
updates and active handoff IDs**, **Open items**, **Live worktree check**, and
**Stale claims**. The stale claims are every `❌ gone` item, listed as
candidates for the next `harvest` run to correct; `brief` itself changes
nothing.

## harvest

`harvest` reviews the current session's outcomes and recent commits, then saves
only durable learnings. It has four modes:

| mode | commits reviewed | records them as reviewed |
|---|---|---|
| `incremental` (the default) | those of the latest 10 that no earlier run recorded | yes |
| `full` | all of the latest 10 | yes |
| `topic` | the latest 10, filtered to the focus | no |
| `backfill` | the readable unreviewed commits of the newest 10-commit slice, within the latest 100, that has one | yes |

A request that names none of `full`, `topic` or `backfill` runs `incremental`
mode without asking; `f` and `t` are shorthands when they are the whole first
word. `topic` needs a focus after the mode word. `backfill` (shorthand `b`) is
selected only as the whole first word, so `topic backfill plan` is a `topic` run.
The window is the latest ten commits in every mode but `backfill`, and it is
bounded, not a cursor: older commits are not reviewed. Session outcomes are
reviewed in every mode.

Every mode reads commit messages one commit per command: it lists SHAs first,
and each message it reads comes from a command that prints that one commit, so a
message is never split out of a multi-commit listing and a body line that happens
to be 40 hex characters cannot pass for the start of another commit. Which commits
it reads depends on the mode. A read is used when the command succeeded, its
result came back inline with no sign of truncation, and its first line is the SHA
asked for; any other read is reported as unread, and that commit is neither
reviewed nor recorded. A host that clips output without saying so cannot be
detected.

**Backfill.** When more than ten commits land between two runs, `incremental`
never sees the excess. `backfill` reaches back to the latest 100: it lists their
SHAs, asks the coverage tool slice by slice (ten at a time) which ones no run has
recorded, and reads a slice's unreviewed commits one commit at a time. It reviews the first
slice with at least one readable unreviewed commit. If it cannot read any
unreviewed commits in a slice, it reports that slice and skips it. It reviews at most one slice per run,
records exactly the commits it read and reviewed, and reports
the positions it checked, the ones it left unchecked, and any commit whose read it
could not use. Run it again to reach the next slice. Commits deeper than 100 are out
of its reach. Coverage is kept per machine, so each machine backfills its own
store.

Saved items are of three kinds: `decision` (architectural choices and their
rationale), `bugfix` (non-obvious root causes and how they were resolved), and
`preference` (explicit user workflow rules). A decision or bug fix taken from a
commit has to state the reason the commit message gives; a commit that does not
say why is skipped. Before each write, `harvest` searches existing memories and
skips a candidate that memory already holds. For each project item that is not
skipped, it also searches two hosts' own memory: Claude Code's for this
repository, whose matches it cites in the item without skipping it, and Codex
CLI's, whose results it only counts in the report, because Codex keeps one tree
for every repository and `harvest` does not check which repository a result is
about. The Codex search is bounded and limited to indexed user-scope sources
under a `.codex/memories` folder, and runs with `record=false`, so it raises no
access count. Kimi Code, OpenCode, Antigravity CLI and Cursor
memories are not checked. Each item, its citations
included, is at most 1,000 characters, with each Korean, Japanese, or Chinese
character counted as two, so that a store indexing with an exact token ceiling (384
tokens under `multilingual-e5-small`) usually keeps it in one chunk. Only the prose is
shortened to fit, never a required citation or a verbatim path, symbol, command
or quote; an item that still does not fit is written anyway and, once `mem_add`
confirms the write, reported as over the limit with its weighted count. Each item has the tags `memory-update`, `memory-update-item`, the
kind, `from-<runtime>`, and `git-head-<sha>`. Items land in the project tier;
only a personal preference you explicitly asked to keep across projects goes to
user scope.

**Review coverage.** In `incremental` mode, `harvest` calls the
`mem_update_coverage` MCP tool on the listed inventory SHAs before reading any
commit message, reads only the commits listed as unreviewed (making no
per-position read when none is unreviewed), and calls `mem_update_coverage`
again once the last `mem_add` has ended to record only the commits whose full
message was read and reviewed, skipping the record call when none was read. In
`full` mode, `harvest` reads the window first, calls `mem_update_coverage` on
the read commits before writing anything, and calls it again on that same list
once the last `mem_add` has ended, even when it saved nothing; when no commit
message was read in full, neither call is made and the run reviews session
outcomes only. In every mode that
records, the record is made only when each `mem_add` call confirmed its write,
or when the run made none: a refusal, an error, or a call that returned no
result is a failed write, nothing is recorded, even when a retry of that call
then succeeds, and the next run reviews those commits again. In `backfill` mode
the checks come first and use the listed SHAs, before any message is read, one
call per slice it walks; the record call passes only the commits of the review
slice that were read and reviewed, and is not made when the walk finds no review
slice.

The workflow in this checkout validates both coverage replies in `incremental`,
`full`, and `backfill` mode. Before writing, it checks that the reply names the
project root and accounts for all SHAs sent. A missing or malformed reply, or a root
mismatch, stops the run. The root must fit on one line and match that path
exactly, allowing separator and letter-case differences on Windows. After recording,
the reply must name the same root and its two counts must add up to the number of SHAs
sent to the recording call. If the workflow cannot confirm that reply, it reports
`coverage: unconfirmed`. Coverage may already have been written, and saved memories stand.

memtomem `0.7.2` and later have the tool, exposed
through `MEMTOMEM_EXTRA_TOOLS=mem_update_coverage`. The plugins' bundled server
configurations set that variable, and so does every registration `mm init --mcp`
writes; a server entry written by hand, or by an earlier `mm init`, has to add
it to its `env`. When a coverage call is due and the tool is missing,
`harvest` stops before writing and names both possible causes: an older server,
or the variable not set. `topic` mode never touches coverage, so it keeps
working either way.

The report names the mode, `git_head`, the commits read, the coverage result,
the saved items with their files and each item's `Entry chunks` value, the
skipped duplicates, and the yield as `commit-derived: <N>` and
`session-derived: <M>`. The `Entry chunks` value is the one `mem_add` printed
for that item. An integer is how many chunks the item's lines fall in, and it
is followed by a note in parentheses when the first of those chunks also holds
earlier text. Items whose value is 2 or more are listed separately. The integer
does not say which text landed in which chunk, and `harvest` never rewrites an
item because of it. For a write `mem_add` confirms, when the value starts with
`unknown`, or the server does not print the line, the report says the count was
not reported and keeps the value when there is one. A write that `mem_add`
refuses or answers with an error, and a call that returns no result, is a failed
write: the report gives that result unchanged, or says no result came back, adds
no file or chunk count, and does not list it among the saved items unless a
retry with the same key confirms the write; where the run would record
coverage, it records nothing. An incremental
run that finds no unreviewed commit and no durable session learning reports
`nothing new`.

## See also

- [Cross-runtime sequential handoff](integrations/cross-runtime-handoff.md):
  a three-runtime pilot (Claude Code, Codex CLI, Kimi Code) with an acceptance
  checklist.
- [사용자 주도 멀티 코딩 에이전트 Handoff 운영 가이드](integrations/user-controlled-handoff-ko.md):
  the Korean operating guide for user-controlled handoffs.
- [MCP Client Setup](mcp-clients.md): registering the server by hand,
  including the `MEMTOMEM_EXTRA_TOOLS` entry that `harvest` needs.
