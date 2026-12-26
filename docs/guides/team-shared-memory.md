# Share project memory through git

[한국어](team-shared-memory-ko.md)

Memories in the `project_shared` tier are Markdown files in the repository, so a team shares
them the way it shares code: commit, push, pull. This guide sets a repository up so that
memories two people save, edit or delete on different branches merge without a conflict.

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
| `.gitattributes` | `.memtomem/memories/** merge=union`, for the day files that older versions still append to |

Run it again whenever you like: it keeps what those files hold and adds only what is missing.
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
and a batch creates one file for the whole batch. Leave out `--file`, `file=` or `file`: a write
to a named file is refused here.

After `git pull`, index what arrived. A running memtomem server that watches the directory does
this itself; otherwise:

```bash
mm index .memtomem/memories
```

### Who wrote it

Each entry carries the tag `author:<name>`, so `mm recall --tag-filter "author:Jay Kim"` lists one
person's memories. The name is [`memory.author`](configuration.md#memory) when you set it, otherwise
`git config user.name` in that repository. The email address is not used. With neither, the entry is
saved without the tag and the result says so. The tag records what the writer's machine was set to;
it does not prove who wrote the entry.

### Edits and deletes

An edit writes the whole edited text to a new file and empties the old one. A delete empties the
file. Emptied files stay in the repository at 0 bytes, because that is what lets two branches change
the same memory and still merge. They hold nothing to index. Leave them where they are.

| On two branches | After the merge |
|---|---|
| Both add a memory | Both are there |
| Both edit the same memory | Both edited versions are there. Each has `> replaces: <token>` in its header, with the same token: the last part of the old file's name. Keep the right one and delete the other. |
| One edits, one deletes | The edited version is there |
| Both delete it | It is gone |

This holds for `git merge`, `git rebase`, `git merge --squash` and `git cherry-pick`; a test runs
every row with each of them.

If an edit stops halfway, the message names the file that holds the edited text and the file that
may still hold the earlier one. The edited text is saved, so do not send the edit again: delete the
entry you do not want.

## Limits

- **A deleted memory can come back after a squash merge.** If a branch was squash-merged and you then
  delete, on that same branch, a memory it had added, merging the branch again restores the text.
  Delete it on a branch made from the merged one.
- **Text stays in git history**, as every committed file does. The privacy guard scans a shared entry
  before it is written, and `force_unsafe` does not apply to this tier.
- **Hand edits are ordinary edits.** Two people who change the same lines of one file in an editor
  get a normal git conflict.
- **Day files from before the setup stay as they are.** They are still searched, and an edit changes
  them in place.
- **A memtomem without this feature keeps appending to the day file.** The union rule keeps both
  sides' lines without conflict markers, and it can interleave two entries. Upgrade everyone to
  avoid that.
- **A damaged `shared-memory.json` refuses shared writes** until it is fixed, instead of going back
  to the day file without saying so.

Your own notes are unaffected: the `user` and `project_local` tiers keep their day files.

## See also

- [Project memory from a git worktree](configuration.md#project-memory-from-a-git-worktree) — a
  linked worktree writes to the main checkout's tier
- [Multi-device sync](multi-device-sync.md) — your personal memories on several machines
- [ADR-0051](../adr/0051-entry-files-for-git-shared-memory.md) — why the files are laid out this way
