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
two people changing different items merged into garbled or doubled text. An entry file therefore holds one entry.

**Nothing is undone.** Every item of a batch is written as one `mem_add`, with that call's own checks under its own lock.
An item that fails leaves the others saved, and the result lists which items were saved, which could not be confirmed, with
the file to look at, and which were not saved and why. "Saved" means that the file which this call created was read back with
exactly the entry in it, and that the index has chunks of it. A write that fails and leaves a file behind is uncertain: its
ledger key stays taken, because a retry could save the entry twice. The project and the layout are decided once for the batch.
When the marker changes meanwhile, the rest of the items are not saved. Input that can be judged before the first write (a secret, an open code fence, the
retired line) still refuses the whole batch. With an idempotency key each item has its own ledger key: a digest of the caller's
key, the project, the namespace argument, the item's place and its content. So a repeat skips what was saved, and
another batch under the same key is another write, also after a batch elsewhere used that key. An earlier design undid a failed batch and let a repeat adopt the files of an
interrupted one. Reviews kept finding cases where it removed or adopted a file that was not its own, so it was dropped.

Entry files hold LF line breaks on every platform; CR and CRLF in the saved text become LF.

An explicit `file=` for `project_shared` is refused: two writers naming one file is the conflict this layout removes.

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

- **Delete** writes the line, for the whole memory only. Deleting one of several chunks is refused, and the answer says to
  edit the memory instead, or how to retire the whole file. A chunk is the whole memory when the file on disk has no text outside
  its lines but the heading and the generated header. Text added since the last index therefore stops a delete.
- **Edit** writes the file's whole edited text to a new entry file and indexes it, then writes the line to the old one.
  The new file keeps when the entry was created and who wrote it even if the edit replaced the header. Before the old
  file changes, the new one is read back, through the file that was written, and flushed to disk as far as the platform allows (on
  Windows the file itself is not flushed). It stays locked until the old one is retired. The marker is read again under the new
  file's lock, and again right before the line is written.
- **An edit or a delete reports success only for what it read back**: the line in the old file, no rows of it in the index, and for
  an edit the whole new text in the new file and the index. Once something was written, any other outcome names the files and asks to
  look at them. No file is removed and nothing is put back: another program can have changed a file since. Writing the line and
  indexing it run to their end when the caller is cancelled. A file that is retired already cannot be edited or deleted through a row the index still has.
- **`mem_dedup_remove` refuses a pair with a member in the tier.** Two people can each remove the copy the other keeps.
  That changes two files, so the merge is clean and both copies are gone.
- **An entry file that holds the line, anywhere in it, is retired** and indexes to no chunks. This applies only to a
  file with exactly the name and place §1 gives, in an opted-in `project_shared` tier. One function answers that for the index, the
  writers, `mm mem init` and `mm context memory-migrate`, which skips such a file and says so. Every index pass and check takes its chunks from one
  function, so the rule is there; other readers work from stored chunks. For such a file the index receipt includes that the
  tier opted in, because the marker is not in the file; no other receipt has that field. (Every receipt also names the code that
  wrote it, so a new version indexes all files again once, with or without this layout.)
  A pull that brings only the marker changes no memory file, so a running server does not notice it: `mm index` on the
  tier, once, settles it, and `mm mem init` prints that command. An entry whose own text holds the line is
  refused when it is written.
- **A retired file is left as git merged it.** Rewriting it to the line alone would change files in a checkout whose
  owner did not ask for it.

Two concurrent edits both survive as two memories with the same creation time and author. An edit wins over a concurrent
delete.

Removing old retired files is a later, separate command.

Earlier designs also split a memory on a partial delete, moved entries out of day files and ran `mem_dedup_remove` here. Four
external reviews in a row found cases in that code where text was lost or came back, so the operations were reduced to these two.

### 3. An entry names its author

The entry carries the tag `author:<handle>`. The handle is `memory.author` when configured, otherwise
`git config user.name`, reduced to one bounded line. The email address is never used, and a name from either place that
contains one counts as no name. With neither, the write goes
ahead without the tag and says so in its result.

The index gives every chunk of an entry file the author tag and creation time of its header. The chunker alone would not: it ends
a header's reach at the next heading of the same level or above, and a memory's own text can hold one. Other files are chunked as
before. A tag needs no new header line, chunker rule or column. Released versions read it, `tag_filter` finds it, a change to
it updates metadata without a new embedding, and the ingress guard already scans tags. A separate `> author:` line was
rejected: the chunker drops the header of a tagged entry and keeps that of an untagged one, so the line would be part
of the searchable text only in some entries. The author is what the writer's machine says, not a verified identity.

### 4. Setup

`mm mem init --scope project_shared --entry-files` writes the marker, an ignore rule for `.*.lock` files, and
a `merge=union` rule for entry files only, which it recognises by the shape of their names. It must not cover
day files, nor anything else that holds several entries: there `union` interleaves the entries of two branches without a
conflict (measured: three of seven combinations of edits and deletes gave wrong text). Setup replaces the wider rule that
earlier builds wrote, and refuses another rule that has the same effect. A teammate runs
`mm mem init --scope project_shared` once after cloning. Setup asks Git whether the rules take effect for every shape of name and a
lock file, and does not write the marker when another rule overrules them. Finding a marker never registers a directory by itself:
registration stays an explicit act of trust (ADR-0011).

### 5. Day files from before

A repository that opts in can have day files with many entries. They stay as they are, and an entry in one is edited and
deleted in place, as without the marker. Without `union` a clash in one is a visible conflict, never wrong text. With real git, by
merge, rebase, squash and cherry-pick:

| On two branches | Result |
|---|---|
| Both edit the same entry, or one edits and one deletes it | conflict |
| Both delete the same entry | clean |
| Changes to two different entries | clean, except when both are deleted and are neighbours |
| A version that ignores the marker appends an entry, and the other branch changes the last or only entry | conflict: the append is the neighbour |

The last row was run with merge, rebase and squash. It has one exception: a rebase is clean when both branches made the same delete
and the append is a commit of its own.

## Limits

- **A revert asks when the memory changed since.** Reverting an add, an edit or a delete works, and so does reverting that
  revert, or a merge commit. Reverting an add or an edit whose memory was edited or deleted later is a conflict, because
  the commit's file is a retired line by then. So is reverting an add or an edit on one branch while another branch changes the
  memory. Reverting one of two concurrent edits brings the original text back beside
  the other edit. Reverting one of two deletes of the same memory brings it back, although the other delete stands.
- **`git revert` on a branch that was already squash-merged takes nothing back.** The revert removes files that the merge base
  never had, so to git the branch has not changed, and merging it again keeps the memories, without a word. This is how git
  treats every file, and memtomem has no part in it. A delete made through memtomem on that branch does stay made (§2), and
  so does a revert of the squash commit itself, until that branch is squash-merged again: then the memories come back, also when
  main was merged into the branch first.
- **A revert may not take back a cherry-pick of the same commit on another branch.** The memories of that commit can stay when both
  branches have landed, or come back when the branch with the pick is squash-merged again, always without a conflict. Measured with
  plain git 2.54 for each way to land, in both orders: they are gone for certain only when both branches land by rebase, stay when both are
  merged or squash-merged, and otherwise it depends on the order. A delete made through memtomem on main stays made in all of them.
- **A reverted delete can stay hidden after a second squash merge.** A branch is squash-merged, its memory is deleted on main,
  and the branch is squash-merged again. The file then holds the line and the text. Reverting the delete raises no conflict,
  because the text is there already, but the line stays and the memory stays hidden. `mm index` counts such a file
  (`Still holds text`) and `mm mem init --scope project_shared` lists it. Removing the line by hand, committing and indexing
  brings the memory back.
- **Do not rebase a branch that holds a `git revert` of a memory change until it has landed; use merge.** A rebase replays
  commits one by one, and can then drop text or bring old text back without a conflict. Both cases are pinned by tests:
  - A branch holds a commit, its revert and the revert of that, and is squash-merged. A later rebase skips the commits whose
    change the main branch already has and replays the revert alone, so the text is gone. A delete in that commit is undone the
    same way, and an edit in it goes back to the earlier text.
    `git rebase --reapply-cherry-picks` avoids this one only.
  - You change a memory and revert that change, and a teammate edited or deleted the same memory. A rebase over their
    commit replays the revert, which restores the original text. Merging first does not help when the branch is
    rebased later, because the rebase drops the merge.
- **Reverting your edit after a rebase over a teammate's delete leaves no memory.** The rebased commit only adds the new file, because the
  delete had retired the old one already, so its revert removes the new file and the delete stands. With a merge in place of the
  rebase, the same revert brings the original text back.
- **Text that contains the line `<!-- memtomem: replaced -->` on a line of its own cannot be saved**, by an add or by an edit:
  the save is refused and nothing is written. So is an entry that is only a heading, which no search would find, and a save
  with a line break other than LF, CR or CRLF (such as U+2028): every chunk of that file would be read-only. An edit turns such a
  character into LF.
- **Another program that changes the same file in the same instant is not excluded.** The locks bind memtomem's own writers. An editor
  that removes the new file after it was read back and before the old one is retired leaves neither text in the working tree. The
  answer then names both files. Edits in a day file have the same limit. A program that changes the new file while it is indexed, and
  puts the text back before it is read back, leaves an index of the other text until the next `mm index --force`.
- **A `.gitattributes` rule added later is not noticed until setup runs again.** Setup asks Git about the names it writes and about
  the files that are there.
- **A memory of several chunks cannot be deleted with `mem_delete`.** Write the line to its file and index the file.
- **A memory that the index split to fit its size limit can be neither edited nor deleted by the tools**, as in every tier with or
  without this layout: its chunks are read-only. Measured with one entry: under the 384-token budget of the `multilingual-e5-small`
  profile from between 800 and 1,000 Korean characters, or 1,500 and 1,800 English ones, in one line or many; without a budget, a single
  line from about 2,000. Save the new text as a new memory, then write the line to the old file and index it. Refusing long memories at
  the save was rejected: they can be found and read, and the day file takes them too.
- **On a file system that ignores letter case, a path typed in other letter case can bring retired text back.** `mm index` on
  another spelling of the project's directory stores its files in the user tier, where the line is ordinary text, and a file
  name with its twelve hexadecimal digits in capitals is not an entry file's name. Either way the old text is indexed under that spelling.
- **An edit or a delete in a day file rewrites that file in place**, truncating it and then writing the rest, with or without this
  layout. If the machine stops between the two steps, the file can be left cut off, and Git has the last committed version.
- **Cherry-picking an edit onto a branch that never had the memory conflicts.** The commit changes a file that is not
  there.
- **Cherry-picking a change that both branches made is an empty pick.** Two deletes of one memory are the same change, and
  git stops to ask what to do with a commit that changes nothing.
- **An edit keeps the original author tag.** The tag names who wrote the entry, not who last changed it.
- **The change after a squash merge relies on `merge=union`**, which setup writes to `.gitattributes`. Without that rule
  the merge conflicts.
- **An edit made with a version that ignores the marker can be hidden.** It changes the entry file in place. When another
  branch retires that file at the same time, the merge is clean and the line wins. The edit stays in the file. The same state
  appears without harm after a squash merge, and the two cannot be told apart from the file, so memtomem reports it in
  neutral words: an index pass counts retired files that still hold text, and running `mm mem init` again lists them. Everyone
  sharing a repository should have a version that knows this layout before it is turned on.
- Editing entry files by hand can still conflict, or be merged line by line under `merge=union`.
- A released version that ignores the marker keeps appending to the day file, where two branches conflict as before. It also indexes a retired file as one comment line, or as the text a
  merge left beside it.
- The old text stays in git history, as it does today.
