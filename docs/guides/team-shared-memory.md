# Share project memory through git

[한국어](team-shared-memory-ko.md)

Memories in the `project_shared` tier are Markdown files in the repository, so a team shares
them the way it shares code: commit, push, pull. This guide sets a repository up so that
memories two people save, edit or delete on different branches merge without a conflict.

**Before you start, everyone who shares the repository should have a memtomem that knows this layout.**
Someone on an older version who edits a memory changes its file in place. If somebody else edits or deletes
the same memory at that time, Git merges both without a conflict and the older version's edit is not
searched. [What happens to it](#when-someone-uses-an-older-version) is below.

## Set the repository up, once

From the repository's root:

```bash
mm mem init --scope project_shared --entry-files --confirm-project-shared
git add .memtomem/shared-memory.json .gitignore .gitattributes
git commit -m "Keep one file per shared memory"
```

The command registers the tier on your machine and writes:

| File | What it adds |
|---|---|
| `.memtomem/shared-memory.json` | `{"layout": "entry-files", "version": 1}`. Every memtomem that supports it keeps one file per shared memory here. |
| `.gitignore` | `.memtomem/memories/**/.*.lock`, for the lock file each write leaves beside its entry |
| `.gitattributes` | `merge=union` rules for the new one-memory files, so that a change made after a squash merge stays made. They do not cover day files, where they would mix memories. |

Run it again whenever you like: it keeps what those files hold and adds only what is missing. The one thing it
removes is the wider `merge=union` rule that a preview build wrote. If another rule in
the repository overrules one of these, the command says which check failed and does not turn the setup on.
Add `--dry-run` to see the state first, and `--dry-run --json` for one JSON object.

## Join from a clone, once per machine

```bash
mm mem init --scope project_shared --confirm-project-shared
```

The committed file does not register anything by itself: whose files memtomem indexes stays
each person's decision. When the clone already holds shared memories, the command prints the
`mm index` line that makes them searchable. Run that line.

## Every day

Save as before:

```bash
mm add "We deploy on Tuesdays" --scope project_shared --confirm-project-shared
git add .memtomem/memories && git commit -m "Record the deploy day"
```

An agent does the same with `mem_add(scope="project_shared", confirm_project_shared=True)`.
Each save creates its own file, such as `.memtomem/memories/2026-12-27/2026-12-27-3f9a1c0b7d42.md`,
and a batch creates one file for each of its entries. Leave out `--file`, `file=` or `file`: a write
to a named file is refused here.

**In a linked git worktree**, look at the path after `Added to`. A worktree that is not registered itself uses the main
checkout's memory, so the new file is in the main checkout: run `git add` and `git commit` there. To keep a worktree's
memories on its own branch instead, run the command from [Join from a clone](#join-from-a-clone-once-per-machine) once in
that worktree.

**If your branch holds a `git revert` of a memory change, do not rebase it until it has landed.** Pull with a merge
(`git pull --no-rebase`). A rebase can [drop a memory or bring old text back](#merge-a-branch-that-holds-a-revert)
without a conflict.

After a pull, index what arrived. A running memtomem server that watches the directory does
this itself; otherwise:

```bash
mm index .memtomem/memories
```

**When the setup itself arrives with a pull**, run that command once even if a server is watching. No
memory file changed, so the server has nothing to notice, and memories that were replaced before the pull
can still be found. `mm mem init --scope project_shared` prints the command too.

### Several agents in one checkout

Each agent session starts its own memtomem server, and each of those servers indexes everything a pull brings. For a pull
of 1,000 files with 10 agents we measured 71.5 s of CPU time with separate servers and 9.2 s with one shared server.
So when several agents work in one checkout, start them with `--shared`. Read
[the shared server's guide](shared-daemon.md) first: it is opt-in, does not work on Windows, and searches are slower while
the shared server runs a long index.

### Who wrote it

Each entry carries the tag `author:<name>`, so `mm recall --tag-filter "author:Jay Kim"` lists one
person's memories. The name is [`memory.author`](configuration.md#memory) when you set it, otherwise
`git config user.name` in that repository. The email address is not used, and a name that contains one is
skipped. With neither, the entry is
saved without the tag and the result says so. The tag records what the writer's machine was set to;
it does not prove who wrote the entry.

### Edits and deletes

An edit writes the whole edited text to a new file and replaces the old file's content with one line,
`<!-- memtomem: replaced -->`. A delete replaces the content with the same line. These one-line files stay in
the repository, because that is what lets two branches change the same memory and still merge. memtomem does
not index them. Leave them where they are.

Only a whole memory can be deleted. A long memory is stored as several parts, and deleting one of them is
refused. To remove a part, edit it. To delete the whole long memory, replace everything in its file with the line
`<!-- memtomem: replaced -->` and run `mm index` on the file.

A memory over the index's size limit can be neither edited nor deleted by the tools, in this tier or any other. With the
`multilingual-e5-small` profile, that was the case from about 1,000 Korean or 1,800 English characters. To change
one, save the new text as a new memory, then replace everything in the old file with the line above and run `mm index` on it.
Short memories of one fact each avoid this.

`mem_dedup_remove` does not work on shared memories here. Read both copies and delete the one you do not want.

| On two branches | After the merge |
|---|---|
| Both add a memory | Both are there |
| Both edit the same memory | Both edited versions are there. They have the same creation time and author. Keep the right one and delete the other. |
| One edits, one deletes | The edited version is there |
| Both delete it | It is gone |

This holds for `git merge`, `git rebase`, `git merge --squash` and `git cherry-pick`; a test runs
every row with each of them. When both branches deleted the same memory, a cherry-picked delete has nothing
left to change, and Git asks what to do: `git cherry-pick --skip` drops it.

If an edit stops halfway, nothing is undone. The message names the file that holds the new
text and the file that may still hold the earlier one. Do not send the change again. Look at both files, run
`mm index` on them, and delete the memory you do not want. A delete that stops halfway names its file in the same way.

### Saving several at once

`mem_batch_add` saves its items one by one here, and a failure undoes nothing. The result has a line for each outcome:

| In the result | What to do |
|---|---|
| `Saved: [0] <file>` | Nothing. The number is the item's place in the batch, from 0. |
| `Not confirmed: [1] <file> (<cause>)` | The text may be in that file, whole or in part. Look at the file before you send the item again. If the entry is whole, run `mm index` on the file. If not, delete the file and send the item alone, with a new key if you used one. |
| `Not saved: [2]: <reason>` | Fix the cause and send this item again. |

If any item is not confirmed as saved, the result begins with `Error:`. A batch with a secret, an open code fence or the
line that marks a replaced file in any item is refused before anything is written.

With an `idempotency_key` you can send the same batch again: what is saved already is not saved twice, for 24 hours. An item
whose save was interrupted is reported as `Not confirmed` and is not written again under that key. Look for it with `mm index` and a
search, and if it is not there, send it alone with a new key. Another batch may use the same key, because an item
counts as repeated only at the same place with the same content.

Everywhere else (a repository without this setup, and the `user` and `project_local` tiers) a batch is still all or nothing.

### Undoing with git revert

`git revert` of a commit that saved, edited or deleted a memory works, and so does reverting that revert or a
merge commit. Index afterwards. Seven cases need care:

- **The branch was already squash-merged.** Reverting the commit on that branch and merging it again takes nothing
  back, and Git does not say so. Delete the memories with memtomem. Reverting the squash commit on the main branch
  works too, but only until that branch is squash-merged again.
- **The memory changed since, or on another branch.** Git stops with a conflict, and nothing is lost. `git revert --abort`, then
  edit or delete the memory as it is now.
- **Two people had edited it, and you revert one edit.** The original comes back beside the other edit. Delete
  the one you do not want.
- **Two people had deleted it, and you revert one delete.** The memory comes back, although the other delete stands. Delete it again
  if it should be gone.
- **A teammate deleted the memory you edited, you rebased over that, and you revert your edit.** The memory is gone, because
  their delete stands. If you still need it, save it again.
- **Somebody had cherry-picked the commit you revert.** The memories of that commit can still be there after both
  branches are merged, or come back when the other branch is squash-merged again. Git reports no conflict. Look for
  them on the main branch, and delete them with memtomem: that delete stays.
- **A memory deleted on main, whose branch was squash-merged again afterwards.** The file then holds the text and the line that hides
  it. Reverting the delete raises no conflict, and Git may say there is nothing to commit, but the memory stays hidden. `mm index`
  reports `Still holds text: 1 replaced shared memory`, and `mm mem init --scope project_shared`, run again, lists the
  file under "These replaced memories still hold text". To get the memory back:
  1. Open the file and delete the line `<!-- memtomem: replaced -->`.
  2. Commit the file.
  3. Run `mm index .memtomem/memories`.

### Merge a branch that holds a revert

**Do not rebase a branch that holds a `git revert` of a memory change until it has landed; use merge.** A rebase replays your
commits one by one, and two things can then go wrong, sometimes without a conflict:

- **The branch holds a commit, its revert and the revert of that, was squash-merged, and you rebase it later.** Git skips
  the commits whose change is on the main branch already and applies the revert alone, so the memory disappears.
  A memory that the commit deleted comes back, and one that it edited has its earlier text again.
  `git rebase --reapply-cherry-picks` avoids this, but not the next one.
- **You changed a memory and reverted your change, and a teammate edited or deleted the same memory.** When you rebase over
  their commit, your revert brings the original text back. Merging their commit first is not enough if you rebase
  afterwards, because the rebase drops the merge.

`git pull --no-rebase` and `git merge` avoid both, as long as the branch is not rebased later. `git config pull.rebase false`
makes `git pull` merge in this repository on your machine.

## Day files you already have

Shared memories saved before the setup are in day files, many in one file. They keep working, and you edit and
delete them in place, as before. Changes to different memories in one file merge, unless two memories next to
each other are both deleted. When two branches edit the same memory, or one edits and one deletes it, Git stops
with a conflict that you resolve in the file. It also conflicts when somebody on an older version appends a memory
and you change the one that was last before it.

## When someone uses an older version

Their edit is not lost: it stays in the replaced file, under the line that says it was replaced. memtomem does
not search it, and says so:

- `mm index` and `mem_index` count such files: `Still holds text: 1 replaced shared memory`.
- `mm mem init --scope project_shared`, run again, lists them. With `--dry-run --json` you get all of them
  under `replaced_with_text`.

The same thing happens without harm when a merge after a squash merge keeps the earlier text. The file looks
alike in both cases, so read it. If you need the text, save it again as a new memory.

## Limits

- **Picking only an edit can conflict.** `git cherry-pick` of an edit onto a branch that never had the
  memory stops with a conflict. Pick the commit that added the memory first.
- **An edit keeps the original author.** The tag says who wrote the entry, not who last changed it. An edit
  that names another `author:` itself is taken as given.
- **After a squash merge, a replaced file can hold old text beside the line.** memtomem ignores the whole
  file. A memory whose own text has that line on a line of its own is refused when you save it.
- **A memory that is only a heading is refused**, because no search would find it. Add a line of text.
- **A save with an unusual line break, such as U+2028, is refused**, because the memory could not be changed
  later. The answer names the character. Replace it with an ordinary line break.
- **On a disk that ignores letter case, such as the default on macOS, index with the spelling the disk shows.** `mm index`
  on a path typed in other letter case can bring the text of a replaced or deleted memory back into search.
- **Text stays in git history**, as every committed file does. The privacy guard scans a shared entry
  before it is written, and `force_unsafe` does not apply to this tier.
- **Hand edits are ordinary edits.** When two people change the same lines of one memory file in an editor, the
  union rule keeps both versions of those lines. Edit through memtomem to keep two separate entries.
- **A memtomem without this feature keeps appending to the day file**, so two branches conflict there as they did
  before. It shows a replaced file as one comment line, and its edits can end up
  [in a replaced file](#when-someone-uses-an-older-version).
- **A pull that turns the setup on or off while a save waits refuses that save.** Send it again.
- **A damaged `shared-memory.json` refuses shared writes** until it is fixed, instead of going back
  to the day file without saying so.

Your own notes are unaffected: the `user` and `project_local` tiers keep their day files.

## See also

- [Project memory from a git worktree](configuration.md#project-memory-from-a-git-worktree) — a
  linked worktree writes to the main checkout's tier
- [Multi-device sync](multi-device-sync.md) — your personal memories on several machines
- [ADR-0051](../adr/0051-entry-files-for-git-shared-memory.md) — why the files are laid out this way
