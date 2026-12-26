# Fill memory from history

A project that has been worked on for a while already holds its decisions,
rules, and traps: in commit messages, pull requests, issues, and past agent
sessions. `mm backfill` has your own coding agent read them once and writes
what is worth keeping as memories you can search.

## Run it

You need a Git repository and [Claude Code](https://claude.com/claude-code) or
the Codex CLI, installed and signed in. No other API key is used.

```bash
cd your-project
mm backfill --dry-run    # what would be read, and roughly what it costs
mm backfill              # shows the same, asks once, then runs
mm search "why is ..."   # from inside the project
```

Try it on part of the history first with `--limit 200`, which reads only the
newest 200 items.

You need not wait for the end. History is read newest first and memories are
saved as they pass the checks, so the first ones can be searched from another
terminal after a minute or so. Stop with Ctrl-C at any time: what is saved
stays, and the next `mm backfill` reads the rest. The same goes for a run that
ends early because the agent is signed out or over its limit.

If memtomem or the project's private memory directory is not set up yet, the
same "yes" covers that too: it does what `mm init --non-interactive --preset
minimal` and `mm mem init` do.

| Option | Effect |
|---|---|
| `--agent claude` / `codex` | Choose the agent. The default takes the first one installed. |
| `--model NAME` | Model for the agent, by the agent's own name for it. Claude Code otherwise reads with Haiku and does the last check with Sonnet. |
| `--limit N` | Read only the newest N items. |
| `--since YYYY-MM-DD` | Read nothing older than this date. |
| `--language CODE` | Also write each memory in this language, such as `ko`, `ja` or `de`. The default is your locale's language, and nothing for English. `none` turns it off. |
| `--no-sessions` | Leave out agent sessions on this computer. |
| `--no-github` | Leave out pull requests and issues. |
| `--yes` | Do not ask first. |
| `--json` | Print one JSON object; messages go to stderr. |

## What leaves your computer

The text of the commits, pull requests, issues, and sessions listed before the
question goes to the model provider your agent is signed in to. Secrets that
memtomem's [privacy patterns](configuration.md) recognize are masked first. To
check a statement, the agent also reads files of the current commit, so their
content goes there too, as it does when you work with that agent.
Leave out sessions with `--no-sessions` if they should not be sent. memtomem
keeps the resulting memories, not the text they came from.

## What you get

One section per memory, in Markdown files under
`.memtomem/memories.local/backfill/`, which Git ignores:

```markdown
## Settings load before the store opens

> created: 2026-12-26T15:00:00+00:00
> backfill: 3f9c1a7be204
> tags: ["backfill", "decision", "git-head-<full commit>"]

The loader reads its settings before it opens the store.

Why: Opening first would migrate a store nobody asked for.

Checked: `src/loader.py:12` at 5efeb2870a1b

Source: commit:1a2b3c4d5e6f, pull:12 (2026-05-01)

Also: startup order
```

`Checked:` is the line that showed the statement still holds at that commit.
What no line of today's code shows is not written down; `mm why` still finds it
in the history. A model wrote and checked the text, so open the source before
you rely on something important.

With `--language`, or a locale that is not English, each memory also says the
same in that language, after `Why:`. A question in that language then finds it.
[`mm memory verify`](reference/organization-maintenance.md#check-cited-code--mm-memory-verify)
reports later when the cited code has moved or gone.

## Ask why

A memory is short so that it can be found. The full reason is in the commit it
came from. `mm why` shows both:

```bash
mm why "why does the loader read its settings first"
mm why "what breaks if I drop the retry in fetch" --format context   # for a prompt
```

It searches your memories like `mm search`, then adds:

- **What their sources said.** The commit messages come from Git. The text of a
  pull request or issue that a memory cites is kept, with secrets masked, in
  `.memtomem/backfill/sources/` until you undo the run. A past session is only
  named: its text is never kept. Long texts are cut to the paragraphs nearest the
  memory. A commit that this clone does not have is named as missing.
- **Also in the history.** Up to three more commits, or pull requests and issues
  whose text was kept, that match the question. Nobody has checked these against
  the code.

It needs no `mm backfill` and no model: in a Git repository without memories it
answers from the history alone. In a project that uses memtomem it keeps a small
index of the masked messages in `.memtomem/backfill/history.db`; you can delete it
at any time. In Korean questions it leaves out particles, so `재시도를` finds
`재시도는`.

When a run adds a language, the agent also writes a few questions in it for each
commit, pull request, and issue. They are kept in `.memtomem/backfill/hints.jsonl`
so that a question in your language finds an English commit. They are used for
this search only, never shown, and undone with the run.

Agents call the same as `mem_do(action="why", params={"question": "..."})`.

## Edit, repeat, undo

- **Edit or delete** any section. It is yours from then on: no later run
  changes an edited section or writes a deleted one again.
- **Run it again** when there is new history. Only what no earlier run has read
  is sent.
- **`mm backfill status`** lists the runs and what is left of each.
- **`mm backfill undo`** takes the last run back, or the one you name. It
  removes that run's memories from the files and the index, keeps the ones you
  edited and lists them. The next run reads those sources again.

Run records are in `.memtomem/backfill/`, which Git ignores too. Without them
memtomem cannot tell which sections are unedited, so it leaves all of them
alone.
