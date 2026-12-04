# ADR-0046: A server-wide read-only capability tier for MCP

**Status:** Proposed
**Date:** 2026-12-04
**Tracking issue:** [#2135](https://github.com/memtomem/memtomem/issues/2135)

## Decision

This ADR records the capability boundary settled on 2026-11-12 in
[#2135](https://github.com/memtomem/memtomem/issues/2135#issuecomment-6837689039).

1. **Allowlist reads and fail closed.** Each direct tool and registered
   action declares whether it reads or writes. An unclassified handler
   requires write capability. A read-only server registers only permitted
   direct tools and keeps `mem_do` available. The dispatcher resolves aliases
   and checks the canonical action before its handler runs. Its help lists
   only actions that the server permits.
2. **The operator selects the tier at server startup.** The tier applies to
   every client of the process over stdio, SSE or HTTP. Clients cannot
   change it through a tool argument. Per-connection grants await the OAuth
   2.1 resource-server work in [ADR-0029](0029-mcp-network-transport-auth-stance.md#revisit-triggers).
3. **Capability is independent of tool mode.** `MEMTOMEM_TOOL_MODE` selects
   the named tool surface. The server then applies the capability tier in
   each of `core`, `standard` and `full`.

A read-only call cannot modify memory files or other user content, or write
a file on the caller's behalf. The server forces `record=False` on searches
even when the caller requests recording, so searches neither increment
access counts nor persist query history. Startup migrations and background
indexing have a separate lifecycle. Their proposed behavior follows below.

## Proposed

1. **Select the tier at launch.** Introduce `MEMTOMEM_CAPABILITY` with
   proposed values `read-write` and `read-only`. When unset, preserve
   today's read-write behavior.
   Reject an unrecognized or empty value before serving requests. Freeze the
   tier alongside tool mode, before loading project dotenv files. A shared
   daemon and its stdio bridge must compare the effective tier at admission
   (`_admission.tool_surface_request`). For all three transports (stdio,
   SSE and HTTP), the tier applies to the whole server. A bridge that falls back
   to a standalone server must retain its requested tier. Per-connection
   grants await the OAuth revisit.
2. **Declare and enforce one read allowlist.** Extend the action registration
   metadata in `server/tool_registry.py` and classify direct-only tools too.
   A direct tool and its dispatcher action share one declaration. Treat
   unclassified handlers as writes. Classify by everything the handler can do
   with valid arguments. For example, `export` writes a file and a mutator
   with a dry-run option still requires write capability. First select the
   named tools for the mode and any `MEMTOMEM_EXTRA_TOOLS`, then intersect
   that set with the allowed tools, including in `full`. Keep `mem_do` in
   every mode. In `server/tools/meta.py`, resolve the canonical action,
   check its capability and only then dispatch. Apply the same check to
   dispatcher-only actions such as `ingest`, which have no named tool to
   prune.
3. **Show the effective surface.** Derive `tools/list`, initialize
   instructions, help counts, category and single-action help, aliases and
   spelling suggestions from their respective allowed sets. Show read/write
   in the action catalog using the registration metadata. Destructiveness
   needs its own criterion ([#2135](https://github.com/memtomem/memtomem/issues/2135#issuecomment-7339376858)).
4. **Make permitted searches side-effect free.** Force the effective
   `record=False` server-side for every allowed search path, including
   `mem_search` and direct or dispatched `agent_search`. Use that effective
   value when formatting structured responses too. Audit composite tools
   such as `ask` before allowing them. The search tool can fire a webhook
   outside the pipeline. Suppress caller-triggered callbacks that can
   persist the query independently of `record`.

### Proposed startup and indexing behavior

Serve a prebuilt index. Preserve lazy discovery and, on the first tool or
resource read, require a present, compatible store. If it needs creation or
migration, return an actionable error directing the operator to initialize
or upgrade it with a read-write process. Use a non-migrating config load
and a storage open path that validates the schema without running upgrades
or backfills. Apply that path to MCP resource reads as well as tools, since
either can initialize the runtime.

Skip the file watcher, background indexing and write-capable maintenance
jobs in `AppContext.ensure_initialized` and its recovery paths. An operator
refreshes the index separately. Normal process bookkeeping such as a PID
file is outside the user-content guarantee.

### Acceptance tests for the implementation

| Exercise | Expected result |
| --- | --- |
| Start each of `core`, `standard` and `full` under each tier, including an extra write tool. | Read-write retains today's surface. Read-only lists exactly the permitted direct tools. A permitted read succeeds and an unlisted write cannot be called by name. |
| Dispatch a write with `dry_run=false`, its aliases and spelling variants, a dispatcher-only write, and a newly registered unclassified handler. | Each is refused before the handler runs. Memory files, database rows and export targets are unchanged. Help and hints advertise only callable entries. |
| Search a seeded index with `record` omitted, true and false, through each allowed route. Drain pending tasks. | The matching chunk is returned without an access-count increment, query history row or search webhook. Structured responses that expose recording state report the effective value. |
| Make a tool or resource the first read with a current, outdated or absent store. Change a watched input after a successful read. | Current stores serve reads. Older and absent stores give the operator instruction without creating or migrating an index. No background reindex or maintenance write occurs. |
| Join a shared daemon with a bridge requesting a different tier. Start with an invalid tier. | The mismatch is refused before a session joins. The invalid launch fails closed. |
