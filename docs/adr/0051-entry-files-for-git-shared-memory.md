# ADR-0051: One file per write for git-shared project memory

**Status:** Proposed

**Date:** 2026-12-27

## Context

A `project_shared` write appends to `<repo>/.memtomem/memories/{date}.md`, or to that day's file for its
namespace (ADR-0032). Two people who each save one memory on the same day change the end of the same file, so
the second merge conflicts. Writers on one machine also queue on that file's lock, and a writer that waits past
the budget is refused. An entry does not say who wrote it, and a repository carries nothing that sets the tier
up for the next person who clones it.

## Decision

A repository opts in by committing `.memtomem/shared-memory.json`:

```json
{"layout": "entry-files", "version": 1}
```

Without that file nothing in this ADR applies, and every write produces the bytes it produces today. The marker
governs `project_shared` only. A marker that cannot be read, or that names an unknown layout or version, refuses
`project_shared` writes: falling back to the day file would bring the conflicts back without a message. The marker is
read from the project the write lands in, which for a linked worktree is the registered checkout (ADR-0050).

### 1. A write creates a file

The default target is `{date}/{day-file stem}-{token}.md` under the tier directory. The token is 12 random hex
digits, chosen once per operation before the target is resolved, so a namespace retarget inside the lock keeps it.
This is the name ADR-0043 already decodes for a share copy, so a rebuild restores the namespace in released versions
too, with the limits a day file's name has today (long or unusual namespaces do not decode). The write refuses a file
that exists, and never appends to one. A batch is one write and one file. An explicit `file=` for `project_shared` is
refused: two writers naming one file is the conflict this layout removes.

### 2. A change leaves the old file empty

Two people can change or remove the same memory on two branches. Measured with git 2.54 on one entry file whose
edit keeps most of the text; merge, rebase, squash and cherry-pick gave the same answer in every cell:

| Shape | Both sides edit | One edits, one deletes |
|---|---|---|
| Rewrite in place | conflict | conflict |
| Unlink, write a new file | conflict | conflict |
| Truncate to 0 bytes, write a new file | clean | clean |

Unlinking fails because git pairs the removed file with the similar new one as a rename. With an edit that replaces
most of the text it merged cleanly, so whether it conflicts depends on the edit. So in an opted-in
repository:

- **Delete** removes the chunk's lines as today. When only whitespace would remain, the file is written as 0 bytes
  and kept.
- **Edit** writes the file's whole edited text to a new entry file, then truncates the old one. The new file
  records the old one's token in its header (`> replaces: <token>`).

Both sides produce the same empty file, so it merges as identical. Two concurrent edits both survive as two
memories that name the same `replaces` token, which is how a reader can tell. An edit wins over a concurrent
delete.

An empty file indexes to no chunks. Removing old empty files is a later, separate command.

### 3. An entry names its author

The entry carries the tag `author:<handle>`. The handle is `memory.author` when configured, otherwise
`git config user.name`, reduced to one bounded line. The email address is never used. With neither, the write goes
ahead without the tag and says so in its result.

A tag needs no new header line, chunker rule or column. Released versions read it, `tag_filter` finds it, a change to
it updates metadata without a new embedding, and the ingress guard already scans tags. A separate `> author:` line was
rejected: the chunker drops the header of a tagged entry and keeps that of an untagged one, so the line would be part
of the searchable text only in some entries. The author is what the writer's machine says, not a verified identity.

### 4. Setup

`mm mem init --scope project_shared --entry-files` writes the marker, an ignore rule for `.*.lock` files, and
`.memtomem/memories/** merge=union` for the day files that older versions still append to. A teammate runs
`mm mem init --scope project_shared` once after cloning. Finding a marker never registers a directory by itself:
registration stays an explicit act of trust (ADR-0011).

## Limits

- **A memory removed on a branch that was already squash-merged comes back.** The merge has no common version of
  the file, so git takes the full side over the empty one. Measured; it merges cleanly and restores the text.
- Editing entry files by hand can still conflict.
- A released version that ignores the marker keeps appending to the day file. `merge=union` avoids the marker
  lines there, but it can interleave two entries.
- The old text stays in git history, as it does today.
