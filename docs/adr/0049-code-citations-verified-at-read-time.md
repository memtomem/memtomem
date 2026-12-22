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
Nothing is stored: no table, column, job or status on a chunk. A stored verdict
would be wrong as soon as the next commit landed.

### D2 — Every verdict is relative to a baseline

The baseline is the commit the memory was written against: the one its
`git-head-<sha>` tag names, which `harvest` writes, otherwise the newest commit
on the branch no later than the memory's creation time. Against it, a citation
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

### D3 — Renames are followed commit by commit

Comparing the two ends misses a file that was renamed and then rewritten. The
check finds the commit that deleted the path, reads that commit's own rename,
and repeats for the new name. It starts from the *first* deletion after the
baseline, because a later file may have reused the name.

### D4 — The server runs Git, read-only

The MCP server did not run `git` for `mem_update_coverage`, where the caller
already held the SHAs. Here the answer *is* Git's. The calls are fixed
subcommands (`cat-file`, `check-attr`, `diff-index --cached`, `diff-tree`, `log`,
`ls-files`, `rev-list`, `rev-parse`) with optional locks, external diff drivers, textconv, the fsmonitor hook
and lazy fetches turned off. Memory text reaches Git only as a path after `--`
or after `<commit>:`, and only once it has matched a file in the worktree or
its history; a tag reaches it only as 40 hexadecimal digits. The
worktree is the caller's project root, never a parameter.

Git is never asked to compare the worktree. `git diff` and `git status` pass a
modified file through the `filter.<name>.clean` or `process` command that the
repository's configuration names, so a check that promises to only read would run
arbitrary programs. Git compares commits with the index; memtomem hashes the
cited worktree files itself and compares them with the index. A file whose
attributes convert it (`filter`, `ident`, `working-tree-encoding`) cannot be
compared that way, and the answer says so.

`mm memory verify` opens the configuration and the store read-only. It does not
create, migrate or backfill either; a store from an older release is an error
that says how to upgrade it.

### D5 — The boundary of a search

Memories are read through `recall_chunks`, so held sources and other projects'
notes stay out. Unknown and out-of-boundary chunk ids are reported alike, as a
count.

### D6 — Limits are reported

The answer says when older memories were left out, when the clone is shallow,
when Git could not list the branch's history, and when a limit stopped the run:
60 seconds for all Git calls, 30 for one, 64 MiB of output from one, and 1000
citations. What was not reached is `unverifiable`. A run in which nothing is
cited does not read the index or the history.

These are reported as `unverifiable` rather than handled: a file a sparse
checkout leaves out, a path inside a submodule, a path that reaches outside the
worktree through a symbolic link, and a file moved or deleted only while
resolving a merge.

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
