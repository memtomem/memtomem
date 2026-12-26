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
| `.gitattributes` | `.memtomem/memories/** merge=union`, so that a change made after a squash merge stays made, and for the day files that older versions still append to |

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

A batch that fails is undone as a whole. If its process is killed halfway, what was saved stays. Repeat the
same `mem_batch_add` with the same `idempotency_key` and it completes the batch; without a key, check what is
there before you send it again.

## Limits

- **Picking only an edit can conflict.** `git cherry-pick` of an edit onto a branch that never had the
  memory stops with a conflict. Pick the commit that added the memory first.
- **An edit keeps the original author.** The tag says who wrote the entry, not who last changed it. An edit
  that names another `author:` itself is taken as given.
- **After a squash merge, a replaced file can hold old text beside the line.** memtomem ignores the whole
  file. A memory whose own text has that line on a line of its own is refused when you save it.
- **Text stays in git history**, as every committed file does. The privacy guard scans a shared entry
  before it is written, and `force_unsafe` does not apply to this tier.
- **Hand edits are ordinary edits.** When two people change the same lines of one file in an editor, the
  union rule keeps both versions of those lines. Edit through memtomem to keep two separate entries.
- **Day files from before the setup stay as they are.** They are still searched, and an edit changes
  them in place.
- **A memtomem without this feature keeps appending to the day file.** The union rule keeps both
  sides' lines without conflict markers, and it can interleave two entries. It also shows a replaced
  file as one comment line. Upgrade everyone to avoid both.
- **A pull that turns the setup on or off while a save waits refuses that save.** Send it again.
- **A damaged `shared-memory.json` refuses shared writes** until it is fixed, instead of going back
  to the day file without saying so.

Your own notes are unaffected: the `user` and `project_local` tiers keep their day files.

## See also

- [Project memory from a git worktree](configuration.md#project-memory-from-a-git-worktree) — a
  linked worktree writes to the main checkout's tier
- [Multi-device sync](multi-device-sync.md) — your personal memories on several machines
- [ADR-0051](../adr/0051-entry-files-for-git-shared-memory.md) — why the files are laid out this way
