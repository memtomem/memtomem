# ADR-0049: Code citations are verified against Git at read time, relative to a baseline

**Status:** Proposed
**Date:** 2026-12-22
**Extends:** [ADR-0039](0039-memory-steward-review-first.md) §1 — detection is
deterministic and never writes

## Context

A coding agent's memory is mostly about code, and code moves. A note saying
"parsing lives in `src/old.py`" keeps ranking well after the file is renamed,
and the agent that recalls it either opens a file that is not there or repeats
the claim. Nothing in the store notices: `mm memory doctor` compares notes with
the *index*, not with the code the notes describe.

The `brief` workflow already asks the model to mark every cited path `exists`,
`gone` or `not checkable`. That has the problem #4074 describes for `handoff`:
the answer is fully determined by its inputs, so a model can only get it wrong,
and it is paid for in tokens on every run. It is also only an existence check.
A path that does not exist now may never have existed here.

## Decision

### D1 — A deterministic check, run when asked

`mem_verify_code` (`mem_do(action="verify_code")`) and `mm memory verify` read
file citations out of memory text and ask Git about them. No model is called.
No verdict is stored: no table, column, job or status on a chunk. A stored verdict
would be wrong as soon as the next commit landed.

### D2 — Every verdict is relative to a baseline

The baseline is the commit the memory was written against: the one its
`git-head-<sha>` tag names, which `harvest` writes, otherwise the newest commit
on the branch no later than the memory's creation time. If the tagged commit is
not in the repository, nothing is compared; the date is not used in its place. Against it, a citation
is one of:

| Status | Meaning | Stale |
|---|---|---|
| `gone` | was here, was deleted | yes |
| `moved` | was here, was renamed; the current path is given | yes |
| `symbol_gone` | the file is here, the name in `path::name` was and is not | yes |
| `changed` | the file, or the cited lines, were edited since | no |
| `ok` | unchanged, or edited away from the cited lines | no |
| `unverifiable` | nothing to compare: never in this branch, already gone when the memory was written, several matches, outside the worktree, or one of the cases in D6 | no |

`gone` is only said of a file Git knows was here. A note about another
repository, a proposed file and "removed `src/old.py`" are all absent paths, and
none of them is stale. A question Git failed to answer is `unverifiable` too, never
a definite verdict.

For `path::name`, `name` is the trailing segment after `::` or `.`. In Python
files (`.py`, `.pyi`), both the worktree copy and the baseline blob are checked
with Python's `tokenize` stream and `ast` docstring spans: `#` comments and
module, class, or function docstring literals do not count as mentioning `name`,
whereas any `NAME` token or word-boundary match inside a non-docstring string
literal (including f-strings, `__all__`, forward annotations, and dispatch
tables) keeps the citation live. Non-Python files, and any pair where either
side fails Python parsing or tokenization, fall back symmetrically to a
word-boundary text search so unparsed syntax never produces a false
`symbol_gone`.

A cited path is relative to the registered project's root, in a linked worktree to
the same place below its own top, and to the worktree's top outside every project.
The directory the check runs in does not matter.

### D3 — Renames are followed commit by commit

Comparing the two ends misses a file that was renamed and then rewritten. The
check finds the commit that deleted the path, reads that commit's own rename,
and repeats for the new name. If a name on the way was deleted more than once or
used again after the baseline, by a revert, on a side branch or for another file,
the answer is `unverifiable`. Telling those cases apart is not attempted. The same
holds for a cited path that is still there but may be another file now.

One commit can also rename a file and give its name to another. Git then reports an
edit and a copy, so a commit that changes a file and copies it to a new one makes the
answer `unverifiable` as well. That includes a file which was only split in two. Git
is not asked about copies in merge commits, so a name reused while resolving a merge
can still get a definite verdict.

### D4 — The server runs Git, read-only

The MCP server did not run `git` for `mem_update_coverage`, where the caller
already held the SHAs. Here the answer *is* Git's. The calls are fixed
subcommands (`cat-file`, `check-attr`, `config --get`, `diff-index --cached`,
`diff-tree`, `log`, `ls-files`, `rev-list`, `rev-parse`, `worktree list`) with optional
locks, external diff drivers, textconv, the fsmonitor hook and lazy fetches turned off. Memory text reaches Git only as a path after `--`
or after `<commit>:`, and only once it has matched a file in the worktree or
its history; a tag reaches it only as 40 hexadecimal digits. The
worktree is the caller's project root, never a parameter.

Git is never asked to compare the worktree. `git diff` and `git status` pass a
modified file through the `filter.<name>.clean` or `process` command that the
repository's configuration names, so a check that promises to only read would run
arbitrary programs. Git compares commits with the index; memtomem hashes the
cited worktree files itself and compares them with the index, allowing for the
line endings Git would convert. A file whose worktree copy differs because its
attributes convert it (`filter`, `ident`, `working-tree-encoding`) cannot be
compared that way and is `unverifiable`.

`mm memory verify` opens the configuration and the store read-only. It does not
create, migrate or backfill either; a store from an older release is an error
that says how to upgrade it. SQLite may still leave its `-wal` and `-shm` files
next to a store in WAL mode. The MCP tool runs in a server that has already
opened the store as usual, which can create or upgrade it.

### D5 — The boundary of a search

Memories are read through `recall_chunks`, so held sources and other projects'
notes stay out. Unknown and out-of-boundary chunk ids are reported alike, as a
count. `mm memory verify` in a linked worktree uses the project that ADR-0050
gives the worktree, which for one beside its repository is the main
checkout's. The command also asks git for the main worktree and looks for the
registered project that contains the same place there, not following a symbolic
link in that worktree. It uses that project where the lookup finds none, and
where it is inside the one the lookup finds, as for a project registered in a
subdirectory of its repository (#4476). A worktree with a registered project of
its own keeps it. The command looks in the main worktree only where
`git worktree list` names the worktree at the place it is. With a listing left
stale by a move, until `git worktree repair`, it has only the project the lookup
finds, such as one registered around the worktree. Where the main worktree does
not have the directory, the nearest one above that it has is the place. Where the
lookup cannot tell whose worktree it is, because a worktree list cannot be read or
two registered projects list the worktree, git is not asked. There, and outside
every registered project, it reads user memories only and refuses a project
`--scope`.

### D6 — Limits are reported

The answer says when older memories were left out, when the clone is shallow,
when Git could not list the branch's history, and when a limit stopped the run:
60 seconds for all Git calls, 30 for one, 64 MiB of output from one, and 1000
citations. What was not reached is `unverifiable`. A run in which nothing is
cited does not read the index or the history. Cited lines that the file did not
have at the baseline, and lines inside an uncommitted edit too large to match up,
are `unverifiable`. So is a name that the file mentions neither now nor at the
baseline. A missing file is judged by what it held at the baseline. In a file Git does not track, a cited line or name
is looked up in the file as it is, and is `unverifiable` when it is not there.

These are reported as `unverifiable` rather than handled: a file a sparse
checkout leaves out, a path inside a submodule, a path that reaches outside the
worktree through a symbolic link, a file that is itself a symbolic link, a file
moved or deleted only while resolving a merge, and a file that was not in Git yet
at the baseline and is gone now.

## Consequences

- The registered count goes from 96 to 97; `core` stays at 9 and `standard` at 39.
- It verifies citations, not claims. A note can cite a file that is still there
  and be wrong about it; `changed` is a hint to re-read, which is why it does
  not count as stale.
- A memory saved before its own work is committed has the previous commit as
  its baseline, so that commit shows up as `changed`.
- A note without a `> created:` line is dated by when it was first indexed.
- Ranking is unchanged. No pipeline stage reads a verdict.

## Not decided here

1. **Verdicts in search results.** Marking or demoting stale hits in
   `mem_search` would put a Git call on the hot path and change ranking. It
   needs a latency budget and a Quality Lab comparison first.
2. **Using it in `brief` and `harvest`.** The plugins pin a released server, so
   the workflows can call this action only after a release carries it.
