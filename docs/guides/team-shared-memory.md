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
| `.gitattributes` | A `merge=union` rule for the new one-memory files, so that a change made after a squash merge stays made. It does not cover day files, where it would mix memories. |

Run it again whenever you like: it keeps what those files hold and adds only what is missing. If another rule in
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

After `git pull`, index what arrived. A running memtomem server that watches the directory does
this itself; otherwise:

```bash
mm index .memtomem/memories
```

**When the setup itself arrives with a pull**, run that command once even if a server is watching. No
memory file changed, so the server has nothing to notice, and memories that were replaced before the pull
can still be found. `mm mem init --scope project_shared` prints the command too.

### Who wrote it

Each entry carries the tag `author:<name>`, so `mm recall --tag-filter "author:Jay Kim"` lists one
person's memories. The name is [`memory.author`](configuration.md#memory) when you set it, otherwise
`git config user.name` in that repository. The email address is not used, and a name that contains one is
skipped. With neither, the entry is
saved without the tag and the result says so. The tag records what the writer's machine was set to;
it does not prove who wrote the entry.

### Edits and deletes

An edit writes the whole edited text to a new file and replaces the old file's content with one line,
`<!-- memtomem: replaced -->`. A delete replaces the content with the same line. When you delete one part of
a long memory, the rest moves to a new file. These one-line files stay in the repository, because that is
what lets two branches change the same memory and still merge. memtomem does not index them. Leave them
where they are.

| On two branches | After the merge |
|---|---|
| Both add a memory | Both are there |
| Both edit the same memory | Both edited versions are there. Each has `> replaces: <token>` in its header, with the same token: the last part of the old file's name. Keep the right one and delete the other. |
| One edits, one deletes | The edited version is there |
| Both delete it | It is gone |

This holds for `git merge`, `git rebase`, `git merge --squash` and `git cherry-pick`; a test runs
every row with each of them. When both branches deleted the same memory, a cherry-picked delete has nothing
left to change, and Git asks what to do: `git cherry-pick --skip` drops it.

If an edit stops halfway, the message names the file that holds the edited text and the file that
may still hold the earlier one. The edited text is saved, so do not send the edit again: delete the
entry you do not want.

A batch that fails is undone as a whole. If its process is killed halfway, what was saved stays. Check what
is there before you send it again, with or without an `idempotency_key`.

### Undoing with git revert

`git revert` of a commit that saved, edited or deleted a memory works, and so does reverting that revert or a
merge commit. Index afterwards. Three cases need care:

- **The branch was already squash-merged.** Reverting the commit on that branch and merging it again takes nothing
  back, and Git does not say so. Revert the squash commit on the main branch, or delete the memories with
  memtomem.
- **The memory changed since, or on another branch.** Git stops with a conflict, and nothing is lost. `git revert --abort`, then
  edit or delete the memory as it is now.
- **Two people had edited it, and you revert one edit.** The original comes back beside the other edit. Delete
  the one you do not want.

## Day files you already have

Shared memories saved before the setup are in day files, many in one file. They keep working. When you edit
one, it moves to a file of its own; when you delete one, it leaves the day file. Two branches that change the
same memory, or memories that are apart, merge. Changes to two memories next to each other in one day file
still conflict, and Git shows it.

To move them all at once:

```bash
mm mem init --scope project_shared --entry-files --split-day-files --confirm-project-shared --dry-run
mm mem init --scope project_shared --entry-files --split-day-files --confirm-project-shared
git add .memtomem/memories && git commit -m "One file per shared memory"
```

- **Merge open branches first.** A branch from before the split that changed one of these day files gets a
  conflict there. Keep the one-line version of the day file, then make the change again on the memory's new file.
- Commit your memories before you run it. It refuses otherwise, so that the split is one change of its own.
- Every memory keeps its text, creation time, tags and namespace. No author is added.
- A day file with other text in it, such as a note written by hand, is left as it is and named.
- Memories get new search rows. Use counts, relations and tags you changed only in memtomem's database stay
  with the old rows.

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
