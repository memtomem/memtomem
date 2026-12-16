# ADR-0048: The entity graph is derived at read time, with evidence on every edge

**Status:** Accepted
**Date:** 2026-12-16
**Context:** The store knows which entities each chunk mentions
(`chunk_entities`, populated at index time since #2145 and backfilled at
startup), and `mem_entity_search` can list those mentions. What it cannot answer
is the question a knowledge graph exists for: *what is this entity connected
to*, and *how are these two connected*. This ADR decides how memtomem answers
those, and why it does not do it by storing a graph.

## Background

The usual shape for graph memory is an extraction pass that writes nodes and
typed edges to their own store, and a retrieval step that walks them. That
shape buys typed relations (`uses`, `fixes`) and pays for them three ways:

- **A second copy of the truth.** The graph is extracted from the notes once
  and then lives beside them. Editing or deleting a note does not edit the
  edges it produced, so such systems grow generations, revisions, resets,
  compaction and index migrations to keep the copy honest.
- **A model on the default path.** Rule-based relation extraction is weak, so a
  useful stored graph in practice wants an LLM call per note.
  `llm.enabled=false` is this project's default and its promise.
- **Edges without a receipt.** A stored edge carries a weight, and at best a
  list of source ids that has to be trimmed as it grows. The reader is asked to
  trust the extractor.

Three things already in the repository point the other way:

- ADR-0011 §4 treats the database as derived state; the Markdown files are the
  record.
- ADR-0034 answered "which entities did this session touch" by deriving it from
  rows the store already holds, and stated the rule this ADR inherits: the view
  never claims more than the store currently knows, and says so when entity
  coverage has a gap.
- Chunks already carry a validity window (`valid_from_unix` / `valid_to_unix`)
  that `mem_search(as_of=...)` filters on. A graph built over chunks gets time
  travel from that window without recording anything new.

## Decision

### D1 — Shape: co-mention, computed when asked

A node is `(entity_type, value)`, compared case-insensitively. Two nodes are
linked when one chunk mentions both. The strength of a link is the number of
distinct chunks that do, then the number of distinct source files.

Nothing is written. No table, no column, no relation type, no job. Neighbours
are one self-join on `chunk_entities`; a path is a bounded breadth-first search
over that same read. The join is indexed on `chunk_id`. Finding the entity's
own rows is indexed by type only: values compare `COLLATE NOCASE` and
`idx_entities_type_value` is a binary index, so that step reads every row of
the entity's type. An index that folds case would be a schema change, which
this ADR does not make; see §Consequences on cost.

### D2 — Every edge cites its chunks

An edge is reported with the chunks it stands on: source file, line span, chunk
id and a preview. The caller can open the note and judge the connection, which
is the point: a co-mention is a claim about the text, and the text is right
there.

### D3 — The graph has the same boundary as a search

Graph reads apply held-source visibility, the namespace filter (session
namespace by default, system namespaces hidden), the ADR-0011 scope context and
the validity window. An entity that a search from the same place could not have
returned is not a node. `as_of` defaults to now, so a note retired with
`valid_to` leaves the graph the same day it leaves search results; an explicit
`as_of` shows the graph as it stood.

### D4 — Limits are reported, not hidden

- When `entity_backfill_v1` is not `done`, the answer says coverage is
  incomplete and names the remedy. This is ADR-0034's gate, as a disclosure
  rather than a refusal: a neighbour list with gaps is still useful if it says
  it has them.
- A path search stops at a hop limit, an expansion budget and a per-node
  fan-out. If it stopped at any of them without finding a path, the answer is
  "none found within the limit", never "no connection exists".
- A path that was found is the shortest among the links that were read, not
  necessarily in the graph. The goal is sorted to the front of every read, so
  a direct link is never left out by the fan-out. When a node read only in
  part sits early enough that a chain through its unread neighbours could be
  shorter, the answer says a shorter chain may exist.
- A neighbour list cut at `limit` gives the full count ("15 of 46").
- The "similar entities" offered for a value that did not resolve are read
  behind the same boundary as the lookup (D3), validity window included. An
  entity only a retired note mentions is not suggested.

### D5 — Stepping stones are things with names

Only `person`, `technology` and `concept` entities are used as intermediate
nodes in a path. A `date` joins every note written that day, and `decision` and
`action_item` values are whole sentences that occur once. All six types remain
valid as the start, the goal and as listed neighbours.

### D6 — Surface: one registered tool

`mem_entity_graph` in the `entity` category, reachable as
`mem_do(action="entity_graph")` in `core` mode. It was not folded into
`mem_entity_search` as a parameter because the two return different things: a
list of mentions versus an entity's neighbourhood or a path. The registered
count goes from 95 to 96; `core` stays at 9 and `standard` at 39.

## Consequences

- Nothing to migrate, rebuild, compact or reset, and nothing added to the "FK
  neighbourhood" ADR-0012 asks every migration path to preserve.
- The graph is exactly as good as entity extraction. The default regex
  extractor is conservative; `mem_entity_scan(overwrite=True)` with an LLM
  provider improves the graph without any change here.
- Links are untyped. "Mentioned together" does not say *uses* or *replaced*.
  See §"Not decided here".
- Ranking is unchanged. This ADR adds a read surface and touches no pipeline
  stage, so Quality Lab fingerprints are unaffected.
- Cost is paid per question, not per write. A hub entity with many thousands of
  mentions makes its own neighbour query slower; the path search is bounded by
  its budget regardless.

## Not decided here

1. **Typed, temporal relations.** The bi-temporal assertion tables
   (`memory_assertions`, `assertion_edges`) are still unwritten outside tests.
   They are the place for "X replaced Y on this date" once something writes
   them through the review-first queue; that is ADR-0039's open question 2 and
   this ADR does not fire its trigger.
2. **Graph expansion inside search.** Using neighbours to widen or re-rank
   search candidates would be a new pipeline stage, with the same blast radius
   as enabling `entity_boost`. It needs a Quality Lab comparison first.
3. **Hub correction.** Ranking is by raw shared-chunk count. A rarity-adjusted
   weight is deferred until a store shows a hub drowning the useful links.

## Alternatives considered

**Store extracted nodes and typed edges.** Rejected for the reasons in
§Background: it is a second copy that edits to the notes do not reach, and a
useful one needs a model the default install does not run.

**Materialise a co-occurrence table at index time.** Rejected. It would be
cheaper to read and would have to be rewritten on every re-index, merge,
namespace move and validity edit, and it could not apply the per-caller
boundary in D3 without storing the boundary columns again.

**A parameter on `mem_entity_search`.** Rejected in D6.

## References

- [ADR-0011](0011-canonical-artifact-scope-hierarchy.md) §4, §6 — derived state; the scope context.
- [ADR-0034](0034-session-touched-entities-derived.md) — derive, do not store; the coverage honesty rule.
- [ADR-0039](0039-memory-steward-review-first.md) — open question 2, left open.
- Issue #2145 — entity extraction at index time.
