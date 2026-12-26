# ADR-0050: A registered project answers for its repository's linked worktrees

**Status:** Accepted
**Date:** 2026-12-24
**Context:** The project a memory call belongs to is the deepest registered
root that contains the caller's directory (ADR-0011 §6). A git worktree placed
inside its main checkout is contained by it. A worktree placed beside it is
not, so it has no project: `project_local` writes are refused there, and a
read with an explicit project-tier filter unions every project. Tools that run
one agent per worktree put their worktrees beside the checkout. This ADR
decides how such a worktree finds its project (#3948).

## Decision

### D1. Containment is judged first and is not changed

Whatever path containment answers today, it still answers. That includes a
worktree inside the main checkout, a worktree with a registered tier of its
own (which keeps its own project and its own review-coverage set, ADR-0040),
and a registered directory that happens to contain another repository's
worktree.

Containment compares spellings, so it misses a root registered under another
letter case or Unicode form than the path (#4490). D2 does not answer for such
a directory either: it belongs to the project containment missed, not to a main
checkout elsewhere. The answer stays "no project", as before this decision.
When the disk cannot tell whether it is that root, D5 applies.

### D2. A path no registered root contains may be a listed worktree

Only when containment finds nothing: for each registered project root `R`
whose `R/.git` is a directory, git's own list of that repository's linked
worktrees is read — `R/.git/worktrees/<name>/gitdir`, one file per worktree,
naming the worktree's `.git` file. The path belongs to `R` when it is at or
below such a worktree's top (matched by literal prefix, or by filesystem
identity of the prefix at the worktree's depth when letter case or Unicode
form differs on the volume) **and** the worktree's `.git` file names that same
administration directory. The deepest matching worktree top wins.

The first half is the authority. It is a file inside the registered project's
own `.git`, so nothing in the caller's directory can claim a project. The
second half only removes a stale listing: a worktree deleted without
`git worktree prune` whose path now holds something else.

### D3. The trust boundary is git's

A directory that git itself treats as that repository's worktree is that
project's. The rule is not stronger than that. A directory put at a listed
path, with a `.git` file naming the listed administration directory, passes;
`git log` run there already shows the whole repository.

On the registered side the rule is narrower than git's. `R/.git`,
`R/.git/worktrees` and each record directory must be directories in their own
right; a symlink or a junction there lists nothing, although git follows it.
Two registered roots that reach one administration directory would both be
confirmed for the same worktree, and the order of registration would pick the
project. Read from each root's own directories, a worktree has one owner as
far as links go.

Links are not the only way to one administration directory; a bind mount is
another, and it cannot be told from a directory. So the result is checked
too: when two registered roots are confirmed for the deepest worktree holding
the directory, neither answers. It is treated as D5 treats what cannot be
read, with a message of its own: a project-tier read is refused, and other
calls get no project. The order of registration never picks the project.

### D4. Only a main checkout that is itself registered lists worktrees

A project registered above its repository (`/workspace` registered, the
repository at `/workspace/repo`) has no `/workspace/.git`, so a worktree of
that repository elsewhere gets no project, as before. The same holds for a
tier registered in a subdirectory of the repository, a bare repository, a
checkout whose git directory is elsewhere (a `.git` file or symlink, see D3),
and a registered worktree asked about its repository's other worktrees.

### D5. "Cannot be read" is not "is not a worktree"

A list, a record or a worktree's `.git` file that is absent, a directory, or
malformed answers "not a worktree". One that is there and cannot be read
leaves the question open. ADR-0011 §6 lets an explicit project-tier filter
read every project only when the caller is known to be outside every project,
so for such a filter the lookup refuses with `ProjectWorktreesUnreadable`, a
`ProjectContextUnresolved` with its own path-free message, whenever what
could not be read might change the answer:

- the list, a record, or the directory a record names — the worktree cannot
  be placed, so it may be the one the caller is in;
- whether a registered root or a worktree's top that differs from the path in
  letter case or Unicode form only is the same directory;
- the `.git` file of a worktree that holds the caller's directory and is
  deeper than the deepest worktree confirmed.

A confirmed worktree is the answer whatever could not be read above it, so
the result does not depend on the order the projects are registered in.
Without a project-tier filter the same condition answers "no project", not
the shallower worktree that was confirmed. A default read then covers the
user tier only, and a `project_local` write is refused for want of a project,
as it was before this change: writes are placed by the same answer, and must
not land in a project the directory may not belong to.

The cost is accepted: while one registered repository's worktree list cannot
be read, a project-tier read from any directory outside the registered roots
is refused, since which directories that list names is exactly what is
unknown.

### D6. `mem_project_bind` resolves its target the same way

A bind from a worktree beside the main checkout binds the main checkout's
project, and the result names the worktree on a `Linked worktree:` line. The
workflows that bind accept a root other than their live Git root only with
that line. A target whose project cannot be told (D5) is refused.
(Amended 2026-12-25 with D7. As first written, in #4453, the target was named by
containment alone, because the workflows of the time stopped on any
difference.) The server's own directory
is judged the way a project-tier read judges it, linked worktrees included, so
a bind still cannot move a server from one project to another. That includes
D5: while a worktree list, or a worktree it names, cannot be read, a bind on a
server outside every registered root is refused, because a binding is never
re-checked and would outlast the list becoming readable. The two questions a
project-tier filter asks strictly are asked separately here. The worktree
lookup is strict. The server's directory is not: one that cannot be resolved
is judged by its spelling, since a bind is the remedy the message of that
refusal names (#4050), and the lookup then refuses what it cannot place from
the spelling, while a directory that is simply gone names no worktree and
binds.

### D7. A workflow asks the server which project its directory is in

`brief`, `handoff` and `harvest` call `mem_status` with `project_dir` set to
their live Git root. The server resolves that directory, not its own, and
answers with the project root, the relation (`root`, `linked_worktree`,
`inside`, `none`) and whether its project-scoped calls use the same project.
The workflows go on only with `root` or `linked_worktree` and the same
project, and take the namespace from that root. `HEAD`, the status and the
commits still come from the worktree.

`linked_worktree` means the directory is the top of a listed worktree. D2
answers for every path below one, which is right for a working directory and
wrong for a repository: a separate repository kept inside a worktree is
`inside`, and the workflows stop there, as they do under a registered parent.

A check in the workflow alone was rejected. `<root>/.git` equal to
`git rev-parse --git-common-dir` accepts the main checkout for a worktree that
has its own registered tier, when the server runs in the main checkout.

The worktrees that share a project share one list of handoffs. A record names the
checkout it was saved in, and resume asks before acting on another one's.

## Consequences

- From a worktree beside a registered main checkout, `project_local` memory is
  the main checkout's: reads, writes, `mem_update_coverage`, the health
  snapshot. `mem_status` reports `project_context_source: "linked_worktree"`
  and prints a `Linked worktree:` line; the `Project root:` line stays a bare
  path, because workflows parse it.
- A confirmed `project_shared` write from a worktree lands in the main
  checkout's working tree, on whatever branch is checked out there. That is
  what a worktree inside the main checkout already did.
- Choosing the project reads worktree lists only when containment finds nothing: one directory listing
  per registered main checkout and one bounded read per listed worktree, with
  one more read for a worktree that contains the path. D6 and D7 also read
  the chosen project's own list, to tell a worktree's top from another
  directory inside the project. Nothing is cached.

## Not decided here

1. **Refusing `project_shared` writes from a linked worktree.** It needs a
   decision at every place the `confirm_project_shared` gate lives, with the
   binding carrying where it came from.
2. **`mm mem init` inside a linked worktree.** It registers a tier there,
   which D1 then prefers, splitting the memory per worktree.

## Known limits

- **Hand-edited `commondir` files.** The lookup checks `R/.git/worktrees/<name>/gitdir`
  and the worktree's `.git` file without reading `<admin>/commondir`. A worktree
  of `A` whose `commondir` was edited by hand to name `B/.git` is still
  attributed to `A` rather than to `B` (#4490).

## Alternatives considered

- **Start from the caller's `.git` file.** Two plan reviews found seven
  problems in it: a `.git` symlink borrowing a real worktree's marker, the
  main checkout inferred from a `commondir` file, a registered ancestor of an
  unregistered main checkout granted by a second containment pass. Starting
  from the registered project removes the need to infer the main checkout.
- **Map the worktree before judging containment.** A worktree under a
  registered directory whose main checkout is not registered would go from
  that directory's project to none, which an explicit project-tier filter
  reads as every project.
- **Persist a worktree's identity** (device and inode) to tell a reused path
  from the original. It needs a registration step for every worktree, which
  the tools that create worktrees automatically would have to run each time.
- **An explicit command linking a worktree to a project.** The same cost.

## References

- ADR-0011 §6 (the context boundary), ADR-0040 (coverage identity)
- #3948, #2920 (`mem_project_bind`), #3987, #4050
