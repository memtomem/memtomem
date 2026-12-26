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
`project_shared` writes: falling back to the day file would bring the conflicts back without a message. The layout
is decided once per write, before its target is chosen, and asked again under the target's lock: a marker that arrived or
left while the write waited refuses it, and a retry uses the new layout. The marker is
read from the project the write lands in, which for a linked worktree is the registered checkout (ADR-0050).

### 1. A write creates a file

The default target is `{date}/{day-file stem}-{token}.md` under the tier directory. The token is 12 random hex
digits, chosen once per operation before the target is resolved, so a namespace retarget inside the lock keeps it.
This is the name ADR-0043 already decodes for a share copy, so a rebuild restores the namespace in released versions
too, with the limits a day file's name has today (long or unusual namespaces do not decode). The write refuses a file
that exists, and never appends to one. A batch creates one file per item: when several items shared a file,
two people changing different items merged into garbled or doubled text. An entry file therefore holds one entry. A batch
that fails removes the files it created, so the caller sees all or nothing. A process that dies halfway cannot do that.
With an idempotency key, the tokens follow from the key and the entries, so repeating the call finds the files that were
written, checks them and completes the rest. **Without a key, an interrupted batch leaves a visible part of itself.** An explicit `file=` for `project_shared` is
refused: two writers naming one file is the conflict this layout removes.

### 2. A change retires the old file

Two people can change or remove the same memory on two branches. Measured with git 2.54 on one entry file whose
edit keeps most of the text; merge, rebase, squash and cherry-pick gave the same answer in every cell:

| Shape | Both sides edit | One edits, one deletes |
|---|---|---|
| Rewrite in place | conflict | conflict |
| Unlink, write a new file | conflict | conflict |
| Replace with constant content, write a new file | clean | clean |

Unlinking fails because git pairs the removed file with the similar new one as a rename. With an edit that replaces
most of the text it merged cleanly, so whether it conflicts depends on the edit.

The constant content is one line, `<!-- memtomem: replaced -->`, and not 0 bytes. When a branch that was squash-merged
meets the changed file, git has no common version of it. It then takes the side with text over an empty one, and the
memory came back. Over the line, `merge=union` keeps both, and the line wins: with it, an edit and a delete, merged and
rebased, on the own branch and on another person's, all stayed made.

So in an opted-in repository:

- **Delete** writes the line. When the chunk was only part of a long memory, the rest first goes to a new entry file, as
  an edit's text does.
- **Edit** writes the file's whole edited text to a new entry file and indexes it, then writes the line to the old one.
  The new file records the old one's token in its header (`> replaces: <token>`), and keeps when the entry was created
  and who wrote it even if the edit replaced the header.
- **An entry file that holds the line, anywhere in it, is retired** and indexes to no chunks. This applies only to a
  file with an entry-file name in an opted-in `project_shared` tier. Every index pass and check takes its chunks from one
  function, so the rule is there; other readers work from stored chunks. For such a file the index receipt includes that the
  tier opted in, because the marker is not in the file; every other receipt is unchanged.
  A pull that brings only the marker changes no memory file, so a running server does not notice it: `mm index` on the
  tier, once, settles it, and `mm mem init` prints that command. An entry whose own text holds the line is
  refused when it is written.
- **A retired file is left as git merged it.** Rewriting it to the line alone would change files in a checkout whose
  owner did not ask for it.

Two concurrent edits both survive as two memories that name the same `replaces` token, which is how a reader can tell. An
edit wins over a concurrent delete.

Removing old retired files is a later, separate command.

### 3. An entry names its author

The entry carries the tag `author:<handle>`. The handle is `memory.author` when configured, otherwise
`git config user.name`, reduced to one bounded line. The email address is never used, and a name from either place that
contains one counts as no name. With neither, the write goes
ahead without the tag and says so in its result.

A tag needs no new header line, chunker rule or column. Released versions read it, `tag_filter` finds it, a change to
it updates metadata without a new embedding, and the ingress guard already scans tags. A separate `> author:` line was
rejected: the chunker drops the header of a tagged entry and keeps that of an untagged one, so the line would be part
of the searchable text only in some entries. The author is what the writer's machine says, not a verified identity.

### 4. Setup

`mm mem init --scope project_shared --entry-files` writes the marker, an ignore rule for `.*.lock` files, and
`.memtomem/memories/** merge=union` for the day files that older versions still append to. A teammate runs
`mm mem init --scope project_shared` once after cloning. Setup asks Git whether the rules take effect for an entry and a
lock file, and does not write the marker when another rule overrules them. Finding a marker never registers a directory by itself:
registration stays an explicit act of trust (ADR-0011).

## Limits

- **Cherry-picking an edit onto a branch that never had the memory conflicts.** The commit changes a file that is not
  there.
- **Cherry-picking a change that both branches made is an empty pick.** Two deletes of one memory are the same change, and
  git stops to ask what to do with a commit that changes nothing.
- **An edit keeps the original author tag.** The tag names who wrote the entry, not who last changed it.
- **The change after a squash merge relies on `merge=union`**, which setup writes to `.gitattributes`. Without that rule
  the merge conflicts.
- A retired file can still hold the old text after such a merge. It is not indexed.
- Editing entry files by hand can still conflict, or be merged line by line under `merge=union`.
- A released version that ignores the marker keeps appending to the day file. `merge=union` avoids the marker
  lines there, but it can interleave two entries. It also indexes a retired file as one comment line, or as the text a
  merge left beside it.
- The old text stays in git history, as it does today.
