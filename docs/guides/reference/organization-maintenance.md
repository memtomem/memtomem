# Organization & maintenance

Organize memories into namespaces and keep the index healthy — deduplication, decay, auto-tagging, and `mm memory doctor`.

[← memtomem Reference](../reference.md)

**On this page**

- [4. Namespace — mem_ns_*](#4-namespace--mem_ns_)
- [5. Maintenance — mem_dedup_*, mem_decay_*, mem_auto_tag](#5-maintenance--mem_dedup_-mem_decay_-mem_auto_tag)

---

## 4. Namespace — `mem_ns_*`

Namespaces organize memories into scoped groups.

### Core workflow

```
mem_ns_set(namespace="work")          # set session default
mem_ns_get()                          # check current namespace
mem_ns_list()                         # namespaces with chunks the Sources tree lists
→ Namespaces (3 total):

    default: 200 chunks
    personal: 94 chunks
    work: 150 chunks
```

`mem_ns_list` counts chunks the way the Sources tree lists them: chunks of a held
or pending source are left out, and a namespace with none listed is not shown.
`mem_ns_rename` and `mem_ns_delete` still find it by its stored chunks, and
Settings → Namespaces keeps it with a count of 0 (as `mm agent list` does for agent
namespaces and `shared`).

After `mem_ns_set`, search and add default to that namespace. `mem_index` is
narrower: it stamps the current namespace on sources the index has never seen,
while an already-indexed file keeps the namespace its chunks are stored under —
a re-index does not move content you did not just write. Passing `namespace=`
explicitly still overrides both.

### Namespace metadata

```
mem_ns_update(namespace="work", description="Company project docs", color="#3B82F6")
→ Updated metadata for namespace 'work'

mem_ns_list()
→ Namespaces (3 total):

    default: 200 chunks
    personal: 94 chunks
    work: 150 chunks
```

`mem_ns_list` prints names and chunk counts only. The Web UI shows the
description and color under Settings → Namespaces, and `mm agent list` prints
the description of each agent namespace and of `shared`.

The description is scanned by the write guard on every surface that sets it
(`mem_ns_update`, `mem_agent_register`, `mm agent register --description`, the
Web UI's edit form), and there is no bypass for it. Two of the guard's rules
match a credential label before `:` or `=` whatever follows, so
`description="set password: rotate monthly"` is refused although it holds no
credential. Spaces before the separator (`password = …`), a label inside a
longer word (`mypassword:`) and a JSON-style escape (`password\t=`) match too.
When every match is one of those two rules, the refusal names the label
wording; reword the description, for example `password rotation`. A
description that matches any other rule, such as a provider token or a
quoted-JSON credential, gets the plain refusal. The rules are described under
[Documenting the patterns in a note](core-memory-tools.md#documenting-the-patterns-in-a-note).

### Rename and delete

```
mem_ns_rename(old="project-v1", new="project-v2")   # SQL update, no re-indexing
mem_ns_delete(namespace="archived")                  # deletes all chunks
```

`ns_rename` refuses when the target namespace already exists, so a rename
never silently folds two namespaces together:

```
mem_ns_rename(old="project-v1", new="project-v2", merge=True)
```

`merge=True` consolidates on purpose: the chunks move into `project-v2` and
**that namespace's** description and color are kept (the source's metadata row
is dropped). Where both namespaces hold the *same chunk* — same source file,
same content hash, same start line — the target's copy is kept and the
source's duplicate is deleted; the message reports how many.
`merge` must be a literal `true` — a quoted `"true"` is rejected rather than
coerced.

Both names must be valid namespaces (`:`-separated segments of
`[A-Za-z0-9._-]`), with one exception for `old`: a name already stored
exactly as written can be renamed even when it is not valid. Some writers never
checked names (`mm index --namespace`, namespace rules, raw MCP `mem_add`), so
a store can hold one such as a literal `!system`, which search and recall now
read as "every non-system namespace". Find it with `mem_ns_list` (or under Settings →
Namespaces, which also lists a namespace whose chunks are all held), then move it:

```
mem_ns_rename(old="!system", new="legacy-system")
```

An empty namespace is not covered: rename refuses `old=""` even when it is
stored. Move a file indexed under it with
`mm index <file> --force --namespace <name>` instead.

Re-indexing keeps the new name when all of a file's rows sit in that one
namespace. The old one comes back only if you index the file again with
`--namespace '!system'`, run `--reassign-namespaces` while the rule that
produced it is unchanged, or index the file after its rows were removed, so
change that rule or flag too. A file whose rows span several namespaces is
resolved by the rules again on an ordinary re-index, so its changed chunks can
take the old name again.

The reported chunk count is only the chunk rows. A namespace that was
registered (`ns_update`) but never written to has no chunks, so its rename
reports `0 chunks moved` while the metadata row does move — the message says
which of the two happened. Live sessions follow the rename; share-lineage
records keep the namespace name they were shared under, as a historical fact.

One rough edge after a merge that dropped duplicates: assertions from the
dropped copy are kept (they belong to content the surviving chunk still holds),
so the same assertion can appear twice for those chunks. Extracted entities are
no longer affected — a uniqueness constraint collapses the duplicate mention as
the merge remaps it. Re-indexing the file clears the assertion case.

### Bulk assign — `ns_assign`

Move existing chunks to a namespace without re-indexing:

```
mem_do(action="ns_assign", params={"namespace": "infra", "source_filter": "k8s"})
mem_do(action="ns_assign", params={"namespace": "archive", "old_namespace": "default"})
mem_do(action="ns_assign", params={
  "namespace": "archive",
  "old_namespace": "draft",
  "merge": true
})
```

| Parameter | Description |
|-----------|-------------|
| `namespace` | Target namespace to assign to |
| `source_filter` | Only chunks from paths containing this substring |
| `old_namespace` | Only chunks currently in this namespace |
| `merge` | Keep one copy of overlapping chunks and drop redundant selected copies (literal boolean, default `false`) |

Assignment is chunks-only: namespace metadata and live sessions do not follow
the moved rows. By default an overlap is refused before anything changes. With
`merge=true`, an existing target copy wins; if a path filter selects equivalent
chunks from several source namespaces and the target has no copy, the most-used
source copy wins. The result reports moved and dropped rows separately. As with
namespace rename, quoted `"true"` is rejected rather than coerced into consent.

### Auto-namespace

Derive namespace from subfolder names automatically:

```
mem_config(key="namespace.enable_auto_ns", value="true", persist=True)
```

```
memory_dirs = ["~/notes"]

~/notes/work/api.md       → namespace "work"
~/notes/personal/diary.md → namespace "personal"
~/notes/readme.md          → namespace "default"  (root of memory_dir)
```

Files at the root of a `memory_dir` get the default namespace. Only files inside subfolders get auto-derived namespaces. This prevents the memory_dir folder name itself from becoming an unintended namespace.

For systematic tagging across opt-in provider directories (e.g. the per-project `~/.claude/projects/<project>/memory/` paths added via `mm init`, or cloud-sync roots), declare path → namespace rules in `namespace.rules` instead — see [Namespace rules in the configuration guide](../configuration.md#namespace-rules-path-based-auto-tagging). Rules are evaluated before `enable_auto_ns` and cover use cases where the immediate parent folder name is opaque (UUIDs, generic labels like `memory`).

### Namespace and `agent_id` validation

Caller-supplied `namespace=` and `agent_id=` values are validated
strictly across every public surface (MCP tools, CLI, LangGraph adapter,
context-gateway endpoints) since v0.1.32. Names are split on `:` into
segments; each segment must match `[A-Za-z0-9._-]+` and is rejected if
it contains a slash, backslash, whitespace, comma, or control character,
starts with `-`, or equals `.` / `..`. Empty segments (leading,
trailing, or consecutive `:`) are also rejected.

The `agent-runtime:` prefix is special — it requires exactly one
trailing segment that is itself a valid `agent_id`, so
`agent-runtime:my-agent` is accepted but `agent-runtime:foo:bar`,
`agent-runtime:` (empty), and `agent-runtime:../x` (path traversal) are
not. Any rejection raises `InvalidNameError` with a message starting
`invalid namespace ...` or `invalid agent-id ...`, so log scrapers see
one shape across surfaces.

Accepted namespaces in normal use:

- `default` — the catch-all when nothing is set
- `<word>` — flat names like `work`, `personal`, `project-x`
- `<prefix>:<segment>` — `archive:2026-q1`, `claude-memory:project-foo`,
  `agent-runtime:planner`, `shared:lessons`
- `custom:<...>` — your own scheme, subject to the segment rules above

The `agent-runtime:<id>` shape is what `mem_session_start(agent_id=...)`
auto-derives, so scope-bound writes from session-aware tools land
there without a manual `namespace=` argument (see "Multi-agent
workflow" below).

`default` is reserved on that surface: `mem_session_start()` with no
`agent_id` — or with `agent_id="default"` — starts a session that binds
**no** agent, so writes route exactly as they would with no session at
all (`current_namespace` if set, otherwise your namespace rules /
`auto_ns` / `default_namespace`) instead of being redirected into the
hidden `agent-runtime:default`. Pass a real `agent_id` when you
want the isolated `agent-runtime:<id>` scope. The reservation is exact-match
and applies only to this inferred binding: `agent-runtime:default` is still
addressable through an explicit `namespace=` filter or
`mem_agent_search(agent_id="default")`.

---

## 5. Maintenance — `mem_dedup_*`, `mem_decay_*`, `mem_auto_tag`

### Deduplication

```
mem_dedup_scan(threshold=0.92, limit=50)
→ Duplicate candidates: 2 pairs (threshold=0.92):

  [1] exact duplicate
    A (<id-1a>): /path/to/notes/deploy.md:12 — "Deploys go out on Tuesdays after the smoke run passes."
    B (<id-1b>): /path/to/notes/ops.md:40 — "Deploys go out on Tuesdays after the smoke run passes."
  [2] score=0.9412
    A (<id-2a>): /path/to/notes/oncall.md:3 — "Page the on-call engineer when the error rate stays above 2%."
    B (<id-2b>): /path/to/notes/runbook.md:18 — "Page the on-call engineer if the error rate stays above 2 percent."
  Scanned all 412 scannable chunks; near-duplicate search probed 412.

mem_dedup_merge(keep_id="<id-1a>", delete_ids=["<id-1b>"])
→ Merge preview (dry-run): 1 chunks would be deleted, keep_id=<id-1a>
  (no changes -- re-run with dry_run=False to apply)

mem_dedup_merge(keep_id="<id-1a>", delete_ids=["<id-1b>"], dry_run=False)
→ Merge complete: 1 chunks deleted, keep_id=<id-1a>
```

`<id-1a>` and the other ids stand for chunk ids. An applied merge also adds the deleted chunks' tags to the kept chunk, which its answer does not mention.

> **Scan scope**: The pool contains up to `max_scan` eligible chunks (default 500) in chunk ID order. With `after`, the scan starts just after the specified ID and takes up to `max_scan` chunks.
>
> The scan excludes sources on hold or awaiting a check, as well as files containing consolidation summaries for those sources. The eligible count may therefore be lower than the total in `mem_status`. If more chunks qualify than `max_scan` allows, repeated runs without `after` scan the same subset until the eligible chunks or `max_scan` change. The last line shows the coverage, for example `Scanned all 412 scannable chunks` or `Scanned 500 of 39458 scannable chunks (...)`.
>
> **Continuing a scan**: If chunks remain, the last line shows the count and the next cursor, for example `38958 remain: continue with after="<chunk id>"`. Pass that id as `after` to scan the next chunks; the last call's line ends with `reached the end of the store`. `GET /api/dedup/candidates` takes the same `after` and returns `next_after` and `remaining_chunks`.
>
> The cursor is a position in chunk-id order, not an offset: chunks added or removed between two calls do not shift the ones still to come, and the id of a chunk deleted since the last call still works. A chunk added with an id before the cursor is not seen until the next walk from the start.
>
> The scheduled `dedup_scan` job resumes where the last completed run stopped. At the end of the store, it starts over (see [Reading a run record](automation.md#reading-a-run-record)).
>
> When one pool holds more pairs than `limit`, the last line says so (`limit=50 kept 50 of 57 pairs`). To see the remaining pairs, keep the same `after` and increase `limit`. The tool accepts a `limit` up to 500; when one pool holds more pairs than that, the last line says `one call lists at most 500` and names an `offset`, the number of the pool's pairs to skip: scan again with the same `after`, `max_scan` and `threshold` and that `offset`.
>
> While pairs remain, each page's last line names the next `offset`; on the last page the pair clause gives only its range (`offset=500 kept pairs 501 to 501 of 501`) and names no next offset. Omit `offset` when you advance with `after`. The next pool starts at 0 (`continue with after="<chunk id>" and no offset`). `GET /api/dedup/candidates` takes the same `offset` and returns it.
>
> Reducing `max_scan` changes the pool. Because the exact phase pairs each copy with the oldest copy in that pool, a smaller pool may produce different pairs.
>
> Each page rescans the pool. Exact duplicates appear first and stay in the same order while the pool’s chunks remain unchanged. Near duplicates follow. If several neighbors tie at the cutoff, the search may return a different subset each time.
>
> Adding or removing a near pair shifts the pairs that follow it, so consecutive pages can repeat or omit pairs. Changes to the store can have the same effect. A change in `pairs_found` confirms that the list changed. The same count does not guarantee the same list.
>
> Scanning in batches can report a near pair twice if its members fall in different pools. Use both chunk IDs to identify repeats. For example, scanning 39,397 eligible chunks in batches of 500 took 79 calls. The scan reported 351 of the 404 pairs twice.
>
> The reverse match is not guaranteed. One chunk can find another among its nearest neighbors without appearing among that chunk’s neighbors. The exact phase misses copies with identical content hashes in different pools. Vector search may still report them with a score, but BM25-only stores have no such fallback.
>
> The exact phase compares content hashes only within the pool. It can report duplicates only if at least two copies are in that pool.
>
> The near phase uses each pool chunk’s stored vector to search for neighbors in the user tier and that chunk’s project. A neighbor can be outside the pool. The scan counts chunks without vectors but skips them in this phase. BM25-only stores skip the near phase entirely. The last line reports both cases.
>
> **Performance**: the near phase runs one vector search per pool chunk that has a stored vector (none on a BM25-only store), so its time grows with `max_scan` (on a store of about 51,000 chunks, 500 chunks took 13 s and 5,000 took 136 s). A smaller `max_scan` is faster and scans a smaller subset. The web route and the Maintenance panel stop a scan after 120 s.

> **Removing a copy from its file**: `mem_dedup_merge` deletes only index rows. The next indexing pass restores the text from the file.
>
> To remove the text itself, use `mem_dedup_remove(remove_id, keep_id)`. It removes the lines for `remove_id` and reindexes the file, as `mem_delete(chunk_id)` does for a file on disk. Both files and their stored rows must match their last index receipts. The two chunks must be in different files, and neither file may have another hard link.
>
> Only Markdown files (`.md` and `.markdown`) qualify. A scan can report two identical bodies even when their source lines differ, such as `[[Router-X|router]]` and `[[Router-Y|router]]`. Removal requires matching original lines, body, heading hierarchy, tags, validity, namespace, scope, project root, retrieval context and frontmatter.
>
> Before writing, the indexer splits a preview of the edited file into chunks. Other chunks must keep their content, source spans and context, allowing for shifted line numbers. For example, deleting a heading that a later section inherits fails this check. A missing link definition can leave the indexed text unchanged, so removal also stops if either file contains `]:`, even in a literal example.
>
> If either file is missing, removal fails. In contrast, `mem_delete(chunk_id)` deletes the index row of a missing file. A refusal explains why nothing was removed.
>
> If either file lacks a receipt, run `mm index <file>` and scan again. A completed SQLite index pass records the file and its stored rows even after a memory write, with `--force`, with a namespace override or with context enrichment or automatic summaries enabled. These receipts let removal check the pair without skipping work on the next index pass.
>
> In the Maintenance panel, choose **Keep A** or **Keep B**. The default merges tags and removes the other chunk from the index only. Select the checkbox in the confirmation dialog to delete the indicated lines from the source file instead. This calls `POST /api/dedup/remove` with `remove_id` and `keep_id`. It checks both files, leaves the kept chunk’s tags alone and never falls back to an index-only merge if a check fails.
>
> Read both files first. Matching text can still mean different things, for example when a relative link resolves in different directories.
>
> After removing the lines and before reindexing, the tool checks the kept file and its index rows again against the first check. If they changed or the check cannot finish, the tool tries to restore the removed lines and reports any failure to restore them. The kept file remains unlocked. Changes after the second check or changes undone between checks can go undetected.

### Auto-tagging

```
mem_auto_tag(max_tags=5, dry_run=True)              # preview
mem_auto_tag(max_tags=5)                            # apply
mem_auto_tag(source_filter="notes", overwrite=True) # re-tag specific files
```

> **Tags set here live in the index only.** The file is not edited, so the next index pass over it can replace tags changed only in the index with the file's tags ([what a rebuild restores](../reference.md#what-a-rebuild-restores)).

> **LLM enhancement**: When LLM is enabled (`MEMTOMEM_LLM__ENABLED=true`), `mem_auto_tag` uses semantic analysis for richer tags. Falls back to keyword frequency heuristics when LLM is disabled or fails. See [LLM Providers](../llm-providers.md).

### Entity extraction

The indexer already extracts entities (people, dates, decisions, technologies)
for every chunk it writes, and rewrites them when the chunk is re-indexed — see
`indexing.extract_entities` in [Configuration](../configuration.md#entity-match-boost).
A store indexed by an older release is backfilled automatically: on startup,
chunks that have never had an extraction attempt get the same regex pass, so no
command is needed to catch an existing store up. `mem_entity_scan` is what you
run on top of that: to re-extract with the higher-quality LLM extractor
(`overwrite=True`), or to cover content you deliberately wrote while
`indexing.extract_entities` was off — the one gap the automatic paths leave
alone, because it records an explicit opt-out.

Scan indexed chunks and extract structured entities:

```
mem_entity_scan(dry_run=True)                       # preview
mem_entity_scan()                                   # extract & store
mem_entity_scan(entity_types=["person", "decision"])# specific types only
mem_entity_scan(overwrite=True)                     # re-extract already-scanned chunks
mem_entity_search(entity_type="person")             # query extracted entities
```

By default a chunk that already has entities is skipped — which, now that the
indexer populates them, means a plain `mem_entity_scan()` is a no-op over a
freshly indexed store and `overwrite=True` is the form that does the LLM
upgrade. `overwrite=True` re-extracts every matching chunk, and a chunk whose content no longer yields
any entity has its old rows **cleared** — reported as `Chunks cleared` in the
summary. That matters once [entity boost](../configuration.md#entity-match-boost)
is enabled: entities left over from a previous version of the content would keep
boosting the chunk for a query it no longer matches.

`entity_types` is validated against the six valid types before the scan starts,
and an unknown value is rejected outright. Silently ignoring a typo would make
every chunk look entity-less, which under `overwrite=True` reads as "clear
them all".

When the LLM call for a chunk fails (provider unreachable, a timeout, an
authentication error, or a reply that is neither exactly `NONE` nor contains
at least one valid `TYPE|VALUE` line, judged before the `entity_types` filter),
the scan leaves that chunk as it is: its existing rows are neither replaced nor
cleared, and a chunk without rows stays without them. The summary counts these
as `Chunks left unchanged (LLM extraction failed)`, and the server log has the
error. Fix the provider and rerun with the same options. Under
`overwrite=True` every matching chunk is tried again. A plain rerun tries only
the matching chunks without rows, which is enough, since the others kept the
rows they had. A `NONE` answer is not a failure: it means the content has no
entities, and under `overwrite=True` it clears the chunk's rows as before.

The scan stores nothing from the regex fallback for a failed chunk, so a chunk
without rows stays without them even when the regex extractor would find
something in it.

> **LLM enhancement**: When LLM is enabled, `mem_entity_scan` uses LLM-based structured extraction for higher accuracy (especially person names and decisions). With LLM disabled it uses regex/pattern matching. When an LLM call fails, the chunk is left unchanged (see above) and nothing from the regex fallback is stored.

### Entity graph

`mem_entity_graph` answers what an entity is connected to, and how two entities
are connected. Two entities are linked when the same chunk mentions both, and
every link names the chunks it comes from:

```
mem_entity_graph(entity="Redis")                          # neighbours, strongest first
mem_entity_graph(entity="Redis", neighbor_types=["person"])
mem_entity_graph(entity="Alice", connect_to="Bob")        # shortest chain of co-mentions
mem_entity_graph(entity="Redis", as_of="2026-Q1")         # the graph as it stood then
```

The graph is not stored. It is computed from the entity index when you ask, so
it always matches the index and there is nothing to rebuild after an edit
([ADR-0048](../../adr/0048-entity-graph-derived-at-read-time.md)). It follows
the same rules as a search:

- `namespace` and `scope` work as they do in `mem_entity_search`.
- `as_of` defaults to today, so a note you retired with `valid_to` drops out of
  the graph. Pass a date to see the graph as of that date.
- `entity` matches a stored value exactly, ignoring case. If nothing matches,
  the answer lists similar entities, from the same namespace, scope and date
  the lookup used. When a value is stored under more than one
  type, the most-mentioned type is used unless you pass `entity_type`.

A path uses only people, technologies and concepts as intermediate steps,
because a date would connect every note written that day. `max_hops` is 3 by
default and at most 4. If the search stops at a limit, the answer says no
connection was *found*, not that none exists. If entity coverage is incomplete
on the store, the answer says so and names `mem_entity_scan` as the fix.

The search reads the 40 strongest links of each entity it passes through. A
direct link between the two entities is always found. A longer path is the
shortest among the links that were read, and the answer says when one of the
entities on the way had more links than that, so a shorter chain may exist.
Likewise, when an entity has more neighbours than `limit`, the list is headed
"15 of 46" instead of passing for the whole neighbourhood.

Links mean "mentioned together", nothing more specific. Use the cited chunk to
check the original wording.

### Decay and expiration

Score decay reduces relevance of older memories:

```
mem_config(key="decay.enabled", value="true", persist=True)
mem_config(key="decay.half_life_days", value="30", persist=True)
```

TTL-based cleanup:

```
mem_decay_scan(max_age_days=90)                     # preview
mem_decay_expire(max_age_days=90)                   # delete (dry_run=True by default)
```

### Orphan cleanup

Missing source files are held outside ordinary search while their chunks remain
in the database. A rename also leaves the old path's chunks held. Holds do not
expire automatically; after checking that a file was intentionally removed,
purge it:

```
mm gc orphan-sources                                  # preview (dry-run)
mm gc orphan-sources --apply                          # delete, confirming each group
mm gc orphan-sources --apply --yes --under ~/work/repo/.worktrees   # delete only under a directory
```

The preview groups missing files by the memory dir that owns them, with one
more group for files outside every configured root (removed worktrees, temp
dirs). `--apply` asks once per group, so you can purge one group and keep
another. Some memory dirs, such as `~/.claude/plans`, belong to tools that delete
their own files, and there the indexed chunks are the only copy left: decline
that group rather than purging it, or list the directory in
[`indexing.retain_missing_dirs`](../configuration.md#retain_missing_dirs--keep-chunks-after-their-files-vanish),
which keeps its missing files searchable and out of this list. `--under DIR` (repeatable) limits the
preview and the purge to sources under `DIR`, which is how to make
`--apply --yes` delete less than everything. It matches each source by the
path it was indexed under, which is also what the purge deletes, so a file
that has since become a symlink is matched where the link sits. `DIR` itself
is resolved, so a symlink alias for a directory matches only while the link
exists.

Over MCP, the same cleanup is `mem_do(action="cleanup_orphans")` for the
preview and `mem_do(action="cleanup_orphans", params={"dry_run": false,
"confirm_purge": true})` to delete. `dry_run=false` alone still previews.
`under` takes a directory or a list of them and limits both; there is no
per-group prompt over MCP, so pass `under` to purge less than every group.
Storage `get_chunk`, MCP `mem_read`, `mem_edit`, `mem_delete`, and `mem_related`
can still access held content by ID until it is purged. The MCP tools and Web
routes make one exception: when a file is held because the redaction guard
refused its new content, reading or editing one of its chunks by ID reports the
chunk as not found and changes nothing. Storage `get_chunk` itself still returns
those rows. Remove the
flagged text and run `mm index <file>` to lift that hold. Ordinary search and
the Web source browser and chunk endpoints hide held chunks. A running watcher
checks held files in batches of 100 every five minutes. In degraded mode or
CLI-only use, run `mm index <file>` after restoring a source to make it
searchable again.

One case is still removed without a hold: when a source path now holds a
directory or another non-regular file, its chunks are deleted on the next
event for that path, because it is known not to be an indexable file.

### Runtime health — `mm doctor`

`mm doctor` checks the memtomem *runtime on this machine*: the memtomem
processes registered in the instance registry (MCP servers and the Web UI),
and the runtime directory they coordinate through. It needs no configured store and answers even when none exists. Note
"registered", not "running" — the difference is explained under "Reading the
output" below, and it can be large.

Which doctor to run:

| To check | Run |
|---|---|
| server and Web UI processes, runtime directory | `mm doctor` |
| manual MCP entries for the update coverage tool | `mm doctor` checks Claude user and local settings, `./.mcp.json`, Kimi Code and Codex. A warning means the entry does not explicitly list `mem_update_coverage` in `MEMTOMEM_EXTRA_TOOLS`. Inherited settings or full tool mode may still expose it. |
| a store's disk / index / DB drift | `mm memory doctor` |
| the private multi-device sync repo | `mm sync-doctor` |
| memories that cite code that has since moved or gone | `mm memory verify` |
| client hook settings across tiers & unportable commands | `mm context settings-doctor` |
| Claude Code MCP registrations and plugin conflicts | `mm doctor --claude-mcp` — exits 0 when clear, 1 on a risk, 2 when the check was incomplete; see [Claude Code](../integrations/claude-code.md#option-a-install-the-safe-base-plugin) |

Each MCP client that starts memtomem keeps its own `memtomem-server`
running until the client exits. Even idle editor windows keep their
servers running, so you can end up with dozens on one workstation.
Use `mm doctor` to find them across stores. `mm status` reports only
on the store you select.

```
mm doctor          # human-readable report
mm doctor --json   # structured output for scripting / CI
```

```
✓ runtime directory /tmp/memtomem-501
! 29 live memtomem processes across 7 stores (median age 1.6d, max 8.6d)
  all recorded parents alive
  29 is unusually many — check which clients and services still hold one
✓ instance registry clean (1 root(s) consulted)

     PID    PARENT  STORE           AGE  PARENT STATE
   61732     61502  a2716fceee     8.6d  alive
   ...
```

It is **read-only and never terminates anything.** It also collects no stale
sentinel and creates no runtime directory, so it is safe to run repeatedly and
two runs are comparable. Deciding what to do about what it reports is left to
you: stopping the client that owns a server is the reliable way to release it.

Reading the output:

- **A live parent does not mean the server is in use.** It means some process
  still holds it, which may be an idle session. Do not read "all recorded parents
  alive" as "nothing to clean up"; the count and ages are the signal.
- **`PARENT STATE` is about the parent pid recorded when the server
  registered**, not a live relationship. On Windows a parent pid is never
  reparented and can be reused by an unrelated process, so `alive` there is
  weaker evidence than on Linux or macOS. A recorded parent pid of `1` only
  occurs on POSIX; it means the server was launched by init directly (a service
  or a deliberately daemonized process) *or* that its original parent exited and
  it was reparented — the recorded value alone does not distinguish the two.
- **The report covers successfully registered servers and Web UIs, not every
  process running.** A server or Web UI registers after it opens its store.
  For an MCP server that happens on the first request that needs it — a
  memory tool call or a resource read — or at startup when `warmup.enabled`
  is set. Two things therefore keep a running
  server out of the report: it never opened the store (a client that connects,
  lists tools, and asks for nothing else), or it opened the store but its
  registration failed — that step is best-effort by design, so a coordination
  problem cannot block startup. Either way the server is running and holding
  memory while no command here can see it.

  So `ps` can show more `memtomem-server` processes than `mm doctor` does, and
  the gap can be most of them: on one machine `mm doctor` reported 1 while `ps`
  showed 35, and none of the 34 missing ones had an open store handle, which is
  consistent with the first cause on *that* machine (though a registration that
  failed after opening the store would also have released its handles). How the
  two causes divide in general is not established. Tracked in
  [#2230](https://github.com/memtomem/memtomem/issues/2230).

Exit status is `0` unless the runtime directory itself is unusable (wrong
ownership or permissions, or replaced by a symlink). Accumulated servers and an
incomplete scan are warnings, not failures — a count alone cannot tell an
abandoned server from a busy machine. CI should read `--json` rather than the
exit code.

### Check cited code — `mm memory verify`

A note that names `src/old.py` was right when you wrote it. `mm memory verify`
finds the file citations in your newest memories and asks Git what has happened
to each since. Run it inside the repository. Agents call the same check as
`mem_do(action="verify_code")`.

```bash
mm memory verify                 # the newest 50 memories; lists what needs attention
mm memory verify --all -l 200    # more memories, and the ones with nothing wrong
mm memory verify --json          # structured output
mm memory verify --exit-code     # exit 1 when a memory is stale
```

```text
Checked 3 memories against /work/app at 7b5f6b0139dc: 2 cite code.
Stale: 1 (gone 0, moved 1, symbol gone 0) · changed: 0 · ok: 1 · not checkable: 0

➜ moved — Old module
  /work/app/.memtomem/memories/n.md:1-5 (chunk 0d9c…, written 2026-01-02, baseline 41c2f0a9be13)
  - src/old.py: ➜ moved — now src/parser.py [9e107d9d372b]
```

It reads `src/a.py`, `src/a.py:10-20`, `src/a.py#L10-L20` and `src/a.py::name`
anywhere in a note, and a bare `config.py` in backticks. A path may leave out
leading directories if only one file matches. Directories and files without an
extension are not read.

| Status | Meaning |
|--------|---------|
| `gone` | The file was deleted. The commit is shown when there is one. |
| `moved` | The file was renamed. The current path is shown. |
| `symbol gone` | The file is there but no longer mentions the name after `::` (in Python `.py`/`.pyi` files, `#` comments and docstrings do not count as mentioning the name, while `NAME` tokens and word-boundary matches in non-docstring strings, including f-strings, do). |
| `changed` | The file was edited since the memory was written or, when lines are cited, those lines were. Re-read the memory; it may still be right. |
| `ok` | Unchanged. If only other lines were edited, the new line numbers are shown. |
| `not checkable` | Nothing to compare with: the path was never in this branch, was already gone when the memory was written, matches several files, is outside the worktree or inside a submodule, is a symbolic link, is left out by a sparse checkout, is converted by a Git attribute and differs from the committed copy, had its name used again after a rename or deletion, did not have the cited lines, was compared with a `git-head-<sha>` commit that is not in the repository, was moved or deleted only while resolving a merge, or the run reached its limit (60 seconds or 1000 citations). |

Only the first three count as stale and set `--exit-code`. The comparison starts
from the commit in the memory's `git-head-<sha>` tag, which `harvest` writes, or
else from the newest commit when the memory was created. A memory you save just
before committing the work it describes can therefore show as `changed`.

The check covers citations, not whether the note is true. It calls no model,
sends nothing anywhere, and changes no memory, configuration or repository file.
Git filters and other commands configured in the repository are not run. The command
never creates or upgrades the store, so one written by an older release has to be
upgraded first, for example by `mm status`; SQLite may leave `-wal` and `-shm`
files next to it. The MCP tool runs in the server, which opens the store as
usual, and checks the registered project root; to check a linked worktree, run the
command inside it, where it reads the memories of the
[project that worktree belongs to](../configuration.md#project-memory-from-a-git-worktree).
The command is more specific than those rules: it asks git for the main worktree
and looks for the registered project that contains the same place there. It uses
that project when the rules find none, or when it is inside the one they find, as
for a project registered in a subdirectory of its repository. A worktree with a
registered project of its own keeps it. The command looks in the main worktree only
if `git worktree list` names the current one at the place it is; after a move that
left the list stale, run `git worktree repair`. The command does not ask where the
rules cannot tell whose worktree it is (an unreadable `.git/worktrees`, or two
registered projects listing the worktree); a run there reads user memories only
([ADR-0049](../../adr/0049-code-citations-verified-at-read-time.md)).

### Memory hygiene — `mm memory doctor`

A `memory_dir` can be *registered* yet barely indexed: the filesystem watcher
only reacts to live events, so files that landed while the server was down stay
invisible to `mem_search` until a forced re-walk. The index/TOC file
(`MEMORY.md`) can also drift from what's on disk, and chunks can linger after a
source file is deleted. `mm memory doctor` checks for **3-way drift** between
the files on disk, the links in the index file, and the contents of the
search database.

It is **read-only by default** — without `--fix` it never writes to disk, the
DB, or `config.json`. The DB is opened in SQLite `mode=ro`; a missing or too-old
DB degrades to disk/index checks instead of being created. The one opt-in write
path is `--fix --apply` (see [Fixing broken links](#fixing-broken-links)), which
touches only the index file and never the DB or config.

```
mm memory doctor                 # inspect every configured memory_dir
mm memory doctor <dir>           # scope to one configured memory_dir
mm memory doctor --json          # structured output for scripting / CI
mm memory doctor --fix           # preview removable broken links (dry-run)
mm memory doctor --fix --apply   # remove them from the index file
```

#### Example output

```
■ /Users/you/.claude/projects/-Users-you-Work-myproj/memory
  claude-memory · index=MEMORY.md · indexed 12/15
  ! 3/15 indexable file(s) have no DB chunks — `mem_search` can't find them (run `mm index <dir>`)
      - project_roadmap.md
      - feedback_review_style.md
      - user_role.md
  ✗ 1 DB source file(s) no longer exist on disk — chunks linger after the file was deleted (review with `mm gc orphan-sources`, then use `--apply` after confirming deletion)
      - /Users/you/.claude/projects/-Users-you-Work-myproj/memory/old_notes.md
  ! MEMORY.md over budget: 25600 UTF-16 units (cap 24400); 212 lines without blank ones at either end (cap 200); 2 line(s) over 200 chars (in the file: L8, L40)
      - L8
      - L40

■ /Users/you/notes
  user · indexed 40/40
  ✓ no issues

Summary: 1 error, 2 warn, 0 info.
```

Each dir header line reads `{category} · [index={index_file} ·] indexed {db_covered}/{disk_indexable}`. Glyphs mark severity: `✗` error, `!` warn, `·` info. Up to 8 sample items are listed per finding (`--json` carries them all).

#### Checks

| Check | Severity | What it means | Remediation |
|-------|----------|---------------|-------------|
| `db_coverage` | warn | On disk and indexable, but zero chunks in the DB — `mem_search` can't find it. Files `mm index` skips before chunking (over the size limit, binary, or not a regular file) go to `db_coverage_skipped`. | `mm index <dir>` |
| `db_coverage_skipped` | warn | Discovered on disk with zero chunks in the DB, but `mm index` skips it before chunking (over the 10 MB size limit, binary with null bytes near the start, or not a regular file) — `mem_search` can't find it. | Split or shrink files over the size limit, replace or remove binary files, or add unwanted paths to `indexing.exclude_patterns`. |
| `stale_index` | warn | The file's chunks differ from the stored ones, so `mem_search` may use outdated data. The check splits the file into chunks again and compares content hashes, heading hierarchy, **line ranges**, the section's start line where the database has one, and **retrieval metadata** (**tags** and the **validity window**) with the database. A file edit is one cause: reordering sections changes which neighbors appear in context searches, and editing a `> tags: [...]` blockquote or the `valid_from` / `valid_to` fields can change `mem_search(tag_filter=…)` matches or validity filtering even when the text stays the same. A change on the stored side is another: when the tags a chunk carries were changed in the index (`mm tags`, auto-tagging, the Web UI), the file can be listed here although it is as it was. A file the redaction guard refuses goes to `stale_index_blocked`. A bare `touch` or an identical save does not trigger a warning. The check ignores timestamps because `updated_at` advances on metadata changes and stays unchanged on a no-op reindex. Reindexing detects and resolves a change from two identical chunks to one ([#2123](https://github.com/memtomem/memtomem/issues/2123)). Changes to `> tags: [...]` ([#2124](https://github.com/memtomem/memtomem/issues/2124)) and frontmatter validity dates ([#2140](https://github.com/memtomem/memtomem/issues/2140)) update metadata without regenerating embeddings. | `mm index <file>`. A re-index that succeeds can replace tags changed only in the index with the file's tags. |
| `stale_index_blocked` | warn | The file's chunks differ from the stored ones, as for `stale_index`, but the redaction guard **blocks** indexing. `mm index` **skips** the file: it lists it as blocked, indexes the other files of the run and exits 1. Running `mm index <file>` again will leave the chunks outdated. A match alone does not always block indexing. A Markdown note outside `project_shared` that declares `redaction: documents-patterns` in its frontmatter reindexes normally and appears as `stale_index` instead, if [the declaration can waive every match](core-memory-tools.md#documenting-the-patterns-in-a-note). The report shows how many files are affected and their paths, never the matched text. Items name the path relative to the memory root printed above them (`mm index` itself resolves a relative path against your current directory, so join the two or `cd` to the root first). | Remove or move the matched text, then `mm index <file>`; or, once you have triaged the hit as a false positive, `mm index --force-unsafe <file>`; or, for a **Markdown** note that only documents the patterns, declare `redaction: documents-patterns` in its frontmatter (named only when a listed item is Markdown; it does not help while the note also holds a match the declaration cannot waive, such as a provider token). Both bypasses are audit-logged and hard-refused for `project_shared` files. A re-index that succeeds can replace tags changed only in the index with the file's tags. |
| `rebuild_namespace` | info | The file's chunks are stored in a namespace that `mm index <dir>` into an empty database, with the current configuration, would not give them. Each item shows the stored namespaces and the one a rebuild gives, which comes from the day-file name, a namespace rule, the folder or `default_namespace`. A namespace moved in the database (`mem_ns_rename`, `mem_ns_assign`, archive and promote policies) or named with `--namespace` is the usual cause. A file such a pass would write no chunks for (refused by the redaction guard, or empty) is not listed. The summary also counts files that could not be compared: their stored namespaces could not be read, or their chunks are stored under an older spelling of the path. | None while the database exists. After a rebuild, `mm index --force --namespace <namespace> <file>` puts a file that held one namespace back; one that held several cannot be split again. A name that older versions stored but `--namespace` no longer accepts (`!system`, an empty name) needs a new name. See [What a rebuild restores](../reference.md#what-a-rebuild-restores). |
| `stale_source` | **error** | A DB chunk's source file is missing but has not yet entered a visibility hold. | Review with `mm gc orphan-sources`; purge with `mm gc orphan-sources --apply` after confirming the source is gone. |
| `archived_source` | info | A DB chunk's source file is missing, under a directory listed in `indexing.retain_missing_dirs`, so its chunks stay searchable as the only copy. | None needed. To drop them, remove the directory from `retain_missing_dirs`; `mm gc orphan-sources` then offers them for purge. |
| `held_source` | warn | A source's chunks are retained but hidden from ordinary search. The source may be missing or present but unindexable. | Repair and run `mm index <file>` for wanted sources. For confirmed deletions, review with `mm gc orphan-sources` and purge with `--apply`. |
| `convention_violation` | **error** | An index/meta file (`MEMORY.md` / `README.md` for a `claude-memory` dir) was indexed as searchable content. | `mm purge --matching-excluded --apply` |
| `broken_link` | **error** | A Markdown pointer in the index file (`[title](target.md)`) resolves to a missing target or escapes the memory root. The doctor checks wikilinks (`[[other-memo]]`) separately as `dangling_wikilink`. In `[[memo]](note)`, the text in parentheses is prose. If the raw source cannot account for every occurrence of the same label, the doctor reports `ambiguous_index_line` instead. | `mm memory doctor --fix --apply` removes the `missing_target` subset (see [Fixing broken links](#fixing-broken-links)); fix or remove `outside_root` links by hand. |
| `db_extra` | warn | A DB source exists on disk but falls outside the current indexable set (unsupported extension or excluded path). | Usually expected. If the path is now excluded, `mm purge --matching-excluded --apply` reclaims it; unsupported-extension residue has no targeted fix yet. |
| `index_orphan` | warn | A non-excluded file on disk with a supported extension is not listed in the index file (`MEMORY.md`). | Add a pointer line, or leave it — the TOC is curated. |
| `ambiguous_index_line` | warn | The doctor cannot reliably resolve a link on this line. Possible causes include a link target that isn't a plain relative path — one carrying a query (`live.md?view=1`), a percent-escape (`live%2Emd`), a scheme (`urn:live.md`), whitespace (`<x y.md>`, also at either end, as in `<live.md >`) or a leading `~` (`~/live.md`) — link syntax left unclosed (`- [B](b.md`), or a *contested wikilink label*: a genuine `[[memo]](note)` and an escaped same-name pointer (`[\[memo\]](file.md)`) share the line, both decode to the label `[memo]`, and the doctor cannot tell which occurrence is the wikilink, so neither is trusted. The doctor skips these links and does not count their targets as listed. The intended file may therefore also appear as an `index_orphan`. Ordinary filenames needing markdown escaping (`notes_(v2).md`, `notes_\(v2.md`, `notes_&amp;v2.md`) are *not* flagged — they are read as Markdown and resolve normally. | Rewrite the target as a plain relative filename (`./~draft.md` for a file whose name starts with `~`); for a contested wikilink label, rename the wholly bracketed label if the link is meant as a pointer (un-escaping it makes the occurrence a wikilink instead). This is a warning. `--fix` leaves ambiguous lines unchanged because it cannot prove that the links are dead. If the line also contains a confirmed dead link, `--fix` reports a [skip](#fixing-broken-links) and continues with the rest of the file. |
| `budget` | warn | The index file exceeds its hot-cache budget: 24,400 UTF-16 code units (Claude Code's own unit, not bytes) / 200 lines / 200 chars per line. The first two are measured as Claude Code measures them: blank space at either end of the file is left out, and only a line feed ends a line. One difference remains: Claude Code also leaves out a `---` block at the start and HTML comments, which this command counts, so it can warn early. The 200 chars are this command's own target, since Claude Code loads a longer line whole. `L8` is line 8 of the file, with the blank lines above it counted. An index file over 256 KiB is reported as too large to check: none of its links, wikilinks or unlisted files are checked then. | Trim the index file. |
| `index_missing` | warn | The provider's index file (e.g. `MEMORY.md`) is absent, or could not be read: not a regular file (a named pipe or a directory), not UTF-8, or refused by the system. The finding says which. | Create it, or replace what is at its path with a readable file. Ignore if the dir has no TOC convention. |
| `dangling_wikilink` | info | The index contains a `[[name]]` reference whose target `name.md` is missing or outside the memory root (`[[name\|alias]]` resolves on `name`). Each item names its class, as `broken_link` does: `missing_target` — a *forward reference* (a memory worth writing later, which the [memory conventions](#dangling-wikilinks) allow) or a stale link to a deleted memo, which the doctor can't tell apart; `outside_root` — a name that escapes the root, and may exist there. This finding never fails a run. `--fix` leaves it unchanged. | `missing_target`: write the memo, fix the name, or leave it as a deliberate forward reference. `outside_root`: correct the name by hand — nothing follows a wikilink, so an escape is a naming slip rather than the hazard it is for a pointer. |
| `unchecked_path` | warn | The operating system refused the doctor's look at a path, usually for lack of read or search permission on a directory above it. The path may be a file in the memory directory, a stored source, the target of a pointer or wikilink in the index file, or the memory directory itself (which then shows as `unreadable`). Each item ends with the error's class, such as `[PermissionError]`. A refused look says nothing about whether the path exists, so the path is not reported as `stale_source`, `held_source`, `db_extra`, `broken_link` or `dangling_wikilink`, and `--fix` does not remove its pointer. A pointer whose target could not be checked is no evidence that a file is listed, so a file it may name can still appear as `index_orphan`. A refusal is seen where the operating system meets it on the path as written or on the path it resolves to. A directory that can be opened by name but not listed reports the findings its named paths give and says that files in it were not seen. A memory directory whose own path is refused gets this finding alone. If the doctor maintains an index file for that kind of directory, such as `MEMORY.md`, `--fix` reports an error for it and exits `1`: a path that could not be read can resolve to another directory, whose index file is not the one to edit. | Restore read and search permission on the path and its parent directories, then run the doctor again. |
| `cold_candidate` | info | An indexed file never accessed since indexing (`access_count` 0, `last_accessed_at` unset). | Advisory — a future decay/curation candidate. |
| `copied_chunks` | info | Chunks of this dir whose content hash is also stored under another source file. Counted over chunks of 200 or more characters under sources that are not held or pending, policy summaries left out. The summary gives how many of the dir's chunks have a copy; each item gives how many of them have a copy under one other configured dir, in another file of the same dir, or under no configured dir. A chunk with copies in two of those places is in two items, so the items can add up to more than the summary's count; copies in several files of one place count once. A source is one stored path, so a file stored under two spellings counts as two. In `--json`, `count` is the number of items; the two totals are in `summary`. Copies are separate rows, so one search may return more than one of them. The finding appears only when its read of the store succeeded: without it, the dir was either clean or not compared. | Advisory — often expected, as when a note is kept in two places. To stop indexing a dir that is an unwanted copy, see [Exclude patterns](../configuration.md#exclude-patterns). |
| `frontmatter_invalid` | warn | PyYAML cannot compose the leading `---` block of an indexable `.md` / `.markdown` file (invalid YAML, or nesting past its recursion limit), or the root is not a mapping. The block ends at a `---` line, which may end in spaces or tabs. Only the first line after the opener that starts with `---` followed by a space, a tab or the end of the line is considered: unless the hyphens are followed only by spaces or tabs, that line does not close the block (`--- x`, `--- # note`), and the file is not checked, even when a later line would close one. memtomem reads frontmatter line by line, so unquoted prose that breaks the YAML still indexes, while a YAML reader of the same file gets no `name` / `description`. Each item shows the path, the line number if available, and the PyYAML or Python error class (or `not a mapping`). The report omits the source text and parser message. The check covers only syntax and the root structure. An error that occurs when constructing values (an unknown `!tag`, an impossible date such as `2026-13-45`, a bad `<<:` merge) is not found. Invalid UTF-8 bytes are replaced before parsing, and a file that starts with a byte-order mark is not checked. An empty or comment-only block is not reported. | Quote a free-text value as a double-quoted YAML string; make the block `key: value` lines. |
| `frontmatter_truncated` | info | The effective (last) top-level `name` / `description` is a plain scalar (no quotes, not a `\|` / `>` block) that a `#` comment directly follows, so a YAML reader may see less than was meant (`name: shipped PR #530` reads as `shipped PR`). A block that uses a YAML alias (`*x`) is not checked. Items are the path, line and key. | If the `#` is meant literally, quote the value as a double-quoted YAML string; leave an intended comment as it is. |
| `db_unavailable` | info | No readable memtomem DB at the configured path — only disk/index checks ran. | `mm index` to build the DB. |
| `db_only_state` | info | Counts of working state that is in no file, so a rebuild starts it over: chunks with access counts, use counts or importance scores, cross-reference edges (`--json` splits them by relation type), policy summaries, sessions, schedules and memory policies. Kinds with nothing recorded are left out, and one whose table or column an older database lacks is named as not read (a database without the access count, importance or origin column is reported as `db_unavailable` instead). It covers the whole database even when you name one directory, and a store in use normally shows it. | None. To keep it, back up the database with SQLite's own backup (`sqlite3 <database> ".backup <copy>"`). Copying only the database file can miss recent changes that are still in its `-wal` file. |
| `unowned_chunks` | info | DB sources under no configured `memory_dir` (a dir was removed, or content was added elsewhere). | Re-add the dir to keep it indexed; for a project root that was deleted from disk, `mm gc orphan-projects`. |

`db_unavailable`, `db_only_state` and `unowned_chunks` are store-wide, so they print as top-level lines (`(database)` for the first two, `(unowned)` for the last) rather than under a dir header.

A held source that returns as an excluded, binary, or otherwise unindexable file
stays hidden and appears as `held_source` in `mm memory doctor`. Repair the file
and run `mm index <file>`. If the source is no longer wanted, remove it first,
then review and apply `mm gc orphan-sources`.

#### Exit codes and JSON

The exit code is `0` when clean or when only advisory (warn/info) findings exist, and `1` when any **error**-severity finding is present (`stale_source`, `convention_violation`, `broken_link`). A missing source already under a visibility hold is `held_source` (warn), so it does not fail CI; a missing source that has not entered a hold remains `stale_source` (error). Review held sources with `mm gc orphan-sources` and explicitly purge confirmed deletions.

`--json` emits a stable payload: a top-level `{status, dirs, summary}`, where `status` is `"issues"` when any error- or warn-severity finding exists and `"ok"` otherwise (info-only stays `"ok"`).

```json
{
  "status": "issues",
  "dirs": [
    {
      "path": "/Users/you/.claude/projects/-Users-you-Work-myproj/memory",
      "category": "claude-memory",
      "index_file": "MEMORY.md",
      "exists": true,
      "disk_indexable": 15,
      "db_covered": 12,
      "findings": [
        {
          "check": "db_coverage",
          "severity": "warn",
          "count": 3,
          "summary": "3/15 indexable file(s) have no DB chunks — `mem_search` can't find them (run `mm index <dir>`)",
          "items": ["project_roadmap.md", "feedback_review_style.md", "user_role.md"]
        },
        {
          "check": "stale_source",
          "severity": "error",
          "count": 1,
          "summary": "1 DB source file(s) no longer exist on disk — chunks linger after the file was deleted (review with `mm gc orphan-sources`, then use `--apply` after confirming deletion)",
          "items": ["/Users/you/.claude/projects/-Users-you-Work-myproj/memory/old_notes.md"]
        },
        {
          "check": "budget",
          "severity": "warn",
          "count": 2,
          "summary": "MEMORY.md over budget: 25600 UTF-16 units (cap 24400); 212 lines without blank ones at either end (cap 200); 2 line(s) over 200 chars (in the file: L8, L40)",
          "items": ["L8", "L40"]
        }
      ]
    }
  ],
  "summary": { "error": 1, "warn": 2, "info": 0 }
}
```

> **Read-only by default.** Without `--fix`, `mm memory doctor` reports and never writes. Apply the per-check remediation above — most commonly `mm index <dir>` to close a coverage gap. Reserve `--force` for embedding changes, suspected index corruption, or scope re-resolution after configuration changes because it re-embeds unchanged chunks. It does **not** re-resolve namespaces — each file keeps the namespace its chunks are stored under; applying changed namespace rules to already-indexed files is `mm index --reassign-namespaces` ([ADR-0033](../../adr/0033-force-reembed-vs-namespace-reassignment.md)). Plain indexing already detects heading-only changes and refreshes their retrieval metadata and embeddings.

#### Fixing broken links

`--fix` is the one opt-in write path (contract: [ADR-0020](../../adr/0020-memory-index-write-contract.md)). It is **subtractive only**: it removes index-file pointer lines whose target is a `missing_target` — a `- [title](target)` link that resolves *inside* the memory root but points at a file that no longer exists on disk — and nothing else. Removing a provably-dead pointer is the one curation move that can't conflict with the agent that owns the index file, so it is the only thing `--fix` does. It never adds, reorders, reformats, or trims for budget, and never edits the DB.

```
mm memory doctor --fix           # dry-run: print the lines that would be removed
mm memory doctor --fix --apply   # rewrite the index file (atomic, mode-preserving)
```

Scope and guarantees:

- **Every link on the line must be dead.** `--fix` removes the **whole line**. Every link must be a `missing_target`, and the parser must recognize the entire line as a single `-` or `*` bullet containing links and plain text. This follows [Claude Code's own `MEMORY.md` contract](https://docs.claude.com/en/docs/claude-code/memory) (`- [Title](file.md) — hook`, one per line).

  The tool **skips the line and reports the reason** if it also contains a live, out-of-root, or unreadable link, uses a numbered or `+` bullet, spans multiple lines, or contains link syntax that fails to resolve. Deleting the whole line could remove other pointers. Removing just part of it would require guessing which text belongs to each link, for example around a ` · ` separator. Repair skipped lines manually. The tool still fixes eligible lines in the same file.
- **`missing_target` only.** `outside_root` links (those escaping the memory root) are left alone — the intent is ambiguous (a typo'd path vs. a deliberate out-of-tree reference), so removing them is your call. `budget` (which entries to cut is prose judgement), `index_orphan` (adding a pointer needs a generated title/hook), and the DB-side `stale_source` / `convention_violation` are also out of scope — use their own remediation.
- **Byte-exact otherwise.** Every surviving line keeps its exact content and end-of-line terminator (LF/CRLF) and the file's trailing-newline state is untouched; a `--fix --apply` on a file with no `missing_target` links is a byte-for-byte no-op.
- **Check the exit code for skipped repairs.** `--fix` exits `1` whenever it left a dead pointer behind (in dry-run too), could not read an index file, or refused a directory under `indexing.read_only_memory_dirs` (repairing an index means rewriting it), and `0` when there was nothing to do or every candidate was handled. `--fix --json` keeps the outcomes apart in `status`: `clean` (no dead pointers), `would-fix` / `fixed` (all candidates handled), `would-partial` / `partial` (some candidate skipped), and `error` (an index file could not be read — not a regular file, over 256 KiB, not UTF-8, or an I/O failure, in either the analysis read or the locked `--apply` re-read). If any file could not be read, `error` takes precedence because the report cannot account for that file. Each file object contains `removed` and `skipped` (`{line, text, reason}`) lists plus an `error` message (`null` when the file was read), and `summary` counts `{files, lines, skipped, errors, read_only_refused}`. A refused read-only root is listed by path in a top-level `read_only_refused` array and ranks with `skipped` in `status` (`would-partial` / `partial`) because any dead pointers in that directory remain on disk.
- **Concurrent edits can still conflict.** Before replacing the file atomically, `--apply` rereads it under a sidecar lock. It checks that each candidate is still present, eligible, and dead. This protects pointers an agent edited and links whose targets reappeared.

  The repair counts **physical line occurrences**. A line with two dead links counts once. Only lines identified during the initial scan can be removed. New, distinct pointers are never removed. If the number of copies of an identical line changes, `--fix` skips all copies. Identical lines can appear in different sections, so the count alone cannot identify the copy to keep.

  The agent’s memory hook does not use this lock. It can still write between the final check and the rename. The hook normally writes `MEMORY.md` at session boundaries and the repair is small, but **`--fix` cannot guarantee that concurrent edits survive**. Both the dry run and `--apply` print every line selected for removal. Compare the output with your editor, version control, or agent history.
- **`--apply` reports the final file contents.** The report lists every dead pointer that remains after the write. If the agent added or rewrote a pointer after analysis, `--fix` leaves it in place and reports it. Run `--fix` again to repair it. A pointer the agent has already deleted no longer appears in the report.

#### Dangling wikilinks

A wikilink (`[[other-memo]]` or `[[other-memo|alias]]`) connects memories. The agent memory convention **allows forward references**, so `[[name]]` can refer to a memo you plan to write. The doctor cannot distinguish that case from a link to a deleted memo. It reports `dangling_wikilink` as **informational**. This never fails a run or triggers `--fix`.

**Resolution.** The doctor resolves `[[name]]` to `name.md` in the memory root. It uses `|alias` only for display and drops an Obsidian `#section` suffix. Unlike the [Obsidian import convention](data-config-cli.md#importing-from-obsidian), the doctor accepts an explicit file extension. It resolves `[[name.md]]` to `name.md`, while the importer would produce `name.md.md`. A name that escapes the root is reported as `outside_root`.

**Scope.** Only index-file lines are scanned. Wikilinks inside memo bodies are out of the doctor's scope, which reads the index file only.

**`--fix` can remove a line containing a wikilink.** If every Markdown pointer on a line is dead, the line remains [eligible for removal](#fixing-broken-links). Deleting it also removes any wikilinks on that line. Both the dry run and `--apply` print each affected line so you can check for forward references. This also holds when the wikilink's file could not be checked (`unchecked_path`): a wikilink never spares a line. A Markdown pointer whose target could not be checked does spare it, as any pointer that is not provably dead does.

---
