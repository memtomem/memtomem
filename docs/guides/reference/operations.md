# Operations & troubleshooting

Running the Web UI, auditing managed content, fixing common problems, optional
STM proactive surfacing, and uninstalling.

[← memtomem Reference](../reference.md)

**On this page**

- [Web UI](#web-ui)
- [Sources tab](#sources-tab)
- [Web API and readiness](#web-api-and-readiness)
- [Privacy audits](#privacy-audits)
- [Troubleshooting](#troubleshooting)
- [STM: Proactive Memory Surfacing (Optional)](#stm-proactive-memory-surfacing-optional)
- [Uninstalling memtomem](#uninstalling-memtomem)

---

## Web UI

```bash
mm web                         # http://localhost:8080 (prod surface)
mm web --port 3000             # custom port
mm web -b --port 3000          # run in the background
mm web -b --log-file /tmp/web.log  # background, logging somewhere other than ~/.memtomem/logs/web.log
mm web --open                  # open the browser once the server is up (--timeout N bounds the wait; 0 = none)
mm web status                  # show pid/port/start time
mm web stop                    # stop the tracked Web UI process
mm web --dev                   # adds opt-in maintainer pages
mm web --mode {prod,dev}       # explicit mode (mutually exclusive with --dev)
```

`mm web` opens in **Simple** mode by default, showing the Home, Search, Sources, Gateway, Index, and Settings tabs. The **Gateway** tab opens Context Gateway (Overview, Projects, Skills, Commands, Subagents, MCP Servers, Hooks, Wiki). The **Settings** tab holds Config, Namespaces, and Reset Database.

Turn on **Advanced** in the header to show the Tags and Timeline tabs, plus the Dedup, Age-out, and Export/Import sections inside Settings.

Run `mm web --dev` or set `MEMTOMEM_WEB__MODE=dev` in your shell profile to show maintainer pages (Sessions, Search Runs, Quality Lab, Working Memory, Procedures, Health Report, Redaction). Only development mode allows you to rename or delete namespaces (ADR-0007).

Tab classification changes over time — run `mm web --dev` against your installed version to see the complete surface. The API endpoints backing dev-only pages return 404 in `prod` mode; scripts that hit `/api/sessions`, `/api/scratch`, `/api/namespaces/{ns}/rename`, `DELETE /api/namespaces/{ns}`, etc. need `dev` mode. `GET /api/namespaces` (list) and `PATCH /api/namespaces/{ns}` (cosmetic edit — color, description) are prod-tier and respond in both modes.

### Sources tab

The **Sources** tab groups indexed files under the configured root that owns
them. `memory_dirs`, `project_memory_dirs` and `indexing.read_only_memory_dirs`
each get their own group, and a file under nested roots counts only for the
most specific one. Only files outside every configured root land under
"Other (unregistered)". The tree hides unavailable sources (a missing or
unreadable file, or one waiting for an availability check) and `project_local`
drafts, but they stay in the index. A root's counts leave them out and its
group's first line says how many are hidden.

| What you see | Meaning |
|---|---|
| *read-only* / *project* pill | The root comes from `read_only_memory_dirs` or `project_memory_dirs`. It has no **Remove** button, because Remove only edits `memory_dirs`. |
| *Discovered* | The root has files on disk but nothing indexed yet, and offers **Index**. A root whose indexed sources are all unavailable is not *Discovered*; its group opens with the hidden-count line and offers **Reindex**. |
| "Also delete this directory's indexed chunks" in the Remove dialog | The count includes only chunks that would be deleted. Files covered by another configured root stay indexed and do not count, even when one root contains the other. When nothing would be deleted, the checkbox is replaced by a note that another directory keeps the files indexed. |
| "N files · M chunks" header | The indexed files the tree shows for the selected vendor, "Other (unregistered)" included. It ignores the filter box. |

Three notices mark a list that stopped at 10,000 entries. "Loaded N of M
indexed files across all tabs" appears under the Sources header. "Text matches
stop at N files" appears while the Sources text filter applies. "Listing N of M
sources" appears under the Search tab's source filter.

### Web API and readiness

The local server exposes interactive OpenAPI documentation at `/api/docs` and
the OpenAPI schema it renders at `GET /api/openapi.json`.
Use `GET /api/readiness` for orchestration: it returns `200` when the runtime
is ready and `503` with `startup_unavailable` while required startup components
are unavailable.

Search requests support exact source matching (`source_exact`), `chunk_type`,
creation bounds (`created_from`, `created_before`) and the ADR-0011 tier filter
(`scope` — a value, a comma list or a glob, matching `mem_search(scope=)` and
`mm search --scope`). Timestamps must include a timezone; invalid or reversed
ranges return `422`, as does a `scope` or `namespace` that mixes a comma list
with a glob, or a `scope` naming something other than `user`,
`project_shared` or `project_local`, or a glob selecting none of them — the
tier check is shared with the memory-retrieval surfaces that take a `scope`
filter — `mem_search`, `mem_ask`, `mem_recall`, `mem_timeline`,
`mem_entity_search`, `mm search --scope` and `mm recall --scope` — so the same
spelling is refused on all of them. It does not cover the `--scope` options
that select a *write* tier (`mm pinned`, `mm context`); those take a fixed
choice, not a filter. An empty `scope=` / `namespace=` is read as unset,
so a client that always emits its declared parameters gets the default merge
rather than a filter that matches nothing; `mm recall --scope ""` and
`mem_recall(scope="")` read the same way.

`source_exact` and `chunk_type` are deliberately web-API-only. The nine core
MCP tool descriptions are at their character budget (`test_core_tool_descriptions`),
and every `mem_search` parameter costs roughly 200 characters that every
request in every session pays for, so these two filters are not worth that
per-call price for the demand they have seen. The HTTP API is the surface for
them; see issue #2196 for the decision and what would reopen it. Export accepts a namespace
filter. Initial indexing reports `success`, `partial`, or `failed` so automation
can distinguish a usable partial index from a clean completion and a total
failure.

### Remote access

`mm web` binds the loopback interface (`127.0.0.1`) by default, and **refuses to start** when `--host` is anything else:

```text
Error: --host 0.0.0.0 exposes the Web UI off-loopback. Pass --allow-remote-ui
to acknowledge, paired with --trusted-origin and --trusted-host so the
CSRF/Origin/Host allow-list covers the remote shape.
```

The refusal is deliberate: the Web UI is an **unauthenticated** single-page app — memtomem ships no first-party login ([ADR-0029](../../adr/0029-mcp-network-transport-auth-stance.md)) — so anyone who can reach the port can read and modify your memory store. Exposing it off-loopback takes three flags:

| Flag | Effect |
|------|--------|
| `--allow-remote-ui` | Acknowledge the off-loopback bind. Required whenever `--host` is non-loopback; startup refuses without it. |
| `--trusted-origin HOST` | Add a hostname to the CSRF Origin/Referer allow-list (repeatable); an entry covers every port of that hostname. A loopback origin passes without an entry only when it is the UI's own; every other origin must be named. |
| `--trusted-host HOST` | Add a hostname to the Host-header allow-list (repeatable). Defends DNS rebinding when running with `--allow-remote-ui`. |

A trusted-LAN example — serving the UI to browsers that reach this machine as `workstation.local`:

```bash
mm web --host 0.0.0.0 --allow-remote-ui \
  --trusted-origin workstation.local \
  --trusted-host workstation.local
```

Requests whose `Origin`/`Referer` or `Host` headers are not on the allow-list are rejected by the three-layer request guard — see [SECURITY.md](../../../SECURITY.md#csrf--origin--host-guard-rfc-787) for the full model and the `MEMTOMEM_WEB__CSRF_ENFORCE` rollback valve.

A loopback origin matches the Web UI when its scheme, host, and port match the connection scheme and the `Host` header. The UI rejects requests from pages on a different local port, including local development servers.

Port forwarding works without changes. For example, run `ssh -L 9000:127.0.0.1:8080` and open `http://localhost:9000`. The browser’s origin still matches `Host`.

For a local proxy, forward `Host` with its port (in nginx, use `proxy_set_header Host $http_host;`). If the proxy terminates TLS, send `X-Forwarded-Proto` over a connection from `127.0.0.1`. The server accepts this header from other peers only if you list them in `FORWARDED_ALLOW_IPS`.

If the proxy cannot preserve the origin, `--trusted-origin localhost` accepts all origins on `localhost` regardless of port. The server still sends no CORS headers, so other origins cannot read its responses.

**Anything beyond a trusted LAN needs an authenticating reverse proxy** — TLS plus auth in front, with memtomem still bound to loopback behind it. The [authenticated reverse proxy recipe](../mcp-clients.md#authenticated-reverse-proxy-required-for-public-exposure) (nginx, TLS + Basic auth) applies to the Web UI the same way it does to MCP network transports.

---

## Privacy audits

memtomem applies its redaction guard before managed writes, but historical
content may predate the current patterns. The audit commands below are
read-only: they report findings without deleting, quarantining, rewriting, or
re-embedding anything.

```bash
# Stored database chunks in one explicit memory tier
mm mem rescan --scope user --json
mm mem rescan --scope project_shared --json
mm mem rescan --scope project_local --json

# Historical files under managed _imported/, _fetched/, and sessions/ trees
mm mem rescan-files --json

# Canonical Context Gateway artifacts in one explicit tier
mm context rescan --scope project_shared --json
```

Each command exits `0` when the scan is clean and `1` when it finds a
violation. `mm mem rescan` accepts `--source` to narrow the database scan to
one file or directory. `mm context rescan` requires a scope so CI and audit
logs never rely on an implicit tier.

Review every reported path or chunk before remediation. Move secrets out of
git-tracked content, rotate exposed credentials, and then use the ordinary
edit/delete/re-index workflow appropriate to that source. The audit commands
intentionally have no automatic `--fix` mode.

An upgrade that adds a pattern (0.6.12 added PKCS#8 private keys) does not
re-scan what is already stored. Run `mm mem rescan --scope <tier> --json`,
take the secret out of each reported file, run `mm index <dir>`, and rescan:
it should report nothing. A source it still reports was not reindexed — a
file you deleted, an excluded path, a file over 10 MB, or a file whose
`mm index` run reported an error — so remove those chunks with the delete
workflow instead.

The guard and both rescans also read text with its JSON-style escape
sequences resolved (`\"`, `\\`, `\n`, `\t`, `\uXXXX`, …), up to two levels
deep, so a credential inside a JSON string or a JSON file is found as its
reader will decode it. In `--json` output, a hit's `span_start`/`span_end`
are offsets into the content followed by those resolved copies, each preceded
by a line holding `---`; an offset at or past the content's length points into a copy, and
one secret can be reported once per copy. Other escape syntaxes (YAML `\x`,
TOML `\U`) are not resolved.

---

## Troubleshooting

### "No results found"

1. `mem_stats()` — Check that chunks > 0
2. `mem_index(path="~/notes")` — Re-index
3. Remove filters and try a broader query

### Embedding errors

1. Ollama: `ollama list` to verify model is pulled
2. OpenAI: check `mem_config(key="embedding.api_key")`
3. Check mismatch: `mm embedding-reset` (CLI) or `mem_embedding_reset()` (MCP)
4. Reset to current model: `mm embedding-reset --mode apply-current` then
   `mm index --force ~/notes` — `--force` is load-bearing. A plain `mm index`
   matches the surviving chunks by content hash, reports them `unchanged`,
   and writes no vectors, leaving every search on BM25 alone.

### MCP tools not visible

1. Fully quit and relaunch your MCP client
2. Verify config file path (see [MCP Clients](../mcp-clients.md))
3. `mem_status` — Confirm connection

### MCP server directory changed

If you moved or renamed your memtomem source directory:

1. Update the `--directory` path in your MCP config:
   - **Claude Code**: `claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- uv run --directory /new/path memtomem-server`
   - **Cursor/Windsurf**: edit `mcp.json` and update the `args` array
2. Restart or reconnect the MCP server from your editor (e.g., `/mcp` → Reconnect in Claude Code)
3. If reconnect fails, fully quit and relaunch the editor

### Slow search

1. Reduce `top_k` (default 10)
2. `mem_config(key="search.bm25_candidates", value="30", persist=True)` — Reduce candidate pool
3. Disable one retriever if sufficient: `mem_config(key="search.enable_bm25", value="false", persist=True)`

### "database is locked"

SQLite allows only one writer at a time. If the MCP server and Web UI server both try to write simultaneously, one will get a lock error. Solutions:
1. Run only one write-capable server at a time (read operations are fine concurrently)
2. Retry the operation — the lock is typically brief
3. For production, use a single server process

### Schema version errors after an upgrade

0.6.5 moves the database to schema version 3. The first 0.6.5 process to open
the store migrates it, and the migration is one way. An earlier binary then
stops with `This database has schema version 3, but this memtomem binary only
supports up to 2` and exits 1 without touching the data. Upgrade that copy with
`mm upgrade`. A client that launches its own server, such as an MCP entry
pinned to an earlier `memtomem==` version, has to move to the same release.

Schema version 4 works the same way. It came with code search: the keyword
index holds the parts of the `camelCase` names in code chunks, and every chunk
has a file-name key. A binary that knows only version 3 would write rows
without them, so it stops with `only supports up to 3`.

Schema version 5 adds the line where a Markdown section starts. An older binary
would move a chunk without updating it. No release stopped at version 4, so a
store from 0.8.1 or earlier goes straight to 5.

The migration also checks for servers that already have the store open. If a
registered MCP server or `mm web` has it open, the process that would migrate
changes nothing and fails with a message naming their pids: stop those
processes, then retry. Only registered processes are seen. Short-lived CLI
commands are not, and neither is a Web UI started from a release before the
Web UI registered. A running server re-reads the schema stamp when another
connection writes, and stops serving once the stamp has moved past its
release. Only releases that include that check stop this way, so stop older
servers yourself before upgrading.

### Concurrent MCP + Web server

Running both `memtomem-server` (MCP) and `memtomem-web` simultaneously is supported but has caveats:

- **File watcher overlap**: both servers watch `memory_dirs`. A file created by one server may be re-indexed by the other, causing duplicate chunks. Restart the server that has stale data, or force a full re-index (`mem_index(force=True)`) to reconcile.
- **Orphaned index entries**: interrupted concurrent writes could previously leave orphaned FTS/vec entries causing `constraint failed` errors on subsequent indexing. This is now handled automatically — `upsert_chunks` defensively cleans orphans before INSERT.
- **Lifecycle commands see the Web UI**: the Web UI registers in the instance
  registry like an MCP server once its storage is open. `mm uninstall` and
  `mm reset` refuse while it runs; `--force` does not override that check.
  On macOS and Linux, `mm upgrade` stops a Web UI started with `mm web`. One
  started through the `memtomem-web` entry point has no pid lock for it to
  use, so `mm upgrade` refuses while it runs. On Windows, `mm upgrade` never
  stops processes itself and refuses while any Web UI or server runs. In those
  cases, stop them yourself first.
- **Recommendation**: for typical usage, run only the MCP server. Launch the Web UI on-demand when you need visual browsing.

### Shared daemon

With `memtomem-server --shared NAME`, several client sessions are served by one
background process instead of one server each (macOS and Linux, opt-in). The
lifecycle commands treat that daemon as a server: `mm reset` and `mm uninstall`
refuse while it runs and name the `mm daemon stop` command, and `mm upgrade`
stops it, which ends the sessions connected to it. See
[Share one server between sessions](../shared-daemon.md) for turning it on,
checking that a session joined, and what ends a daemon.

### "swap_recovery_pending" when writing a skill

A skill in the Store is a directory, so replacing it is a two-step rename with
a durable transaction marker. If a previous update was interrupted (crash,
kill, power loss), the next write to that skill reports
`swap_recovery_pending` — as an HTTP `409` from the Web UI, a
`refused: swap_recovery_pending: …` result from the MCP tools, or a one-line
error on the CLI. It means **the operation you just requested did not run**,
and nothing was deleted.

What to do:

1. Retry the write (or run the same Pull/install again). Every skill writer
   runs the recovery machine first, and in the common cases it converges on
   its own — completing the interrupted promotion or rolling back to the
   pre-image — after which your operation proceeds normally.
2. If the error persists, the machinery has hit the deliberately fail-closed
   case: two candidate trees survived and which one is the original is
   ambiguous. The message names both paths — inspect them by hand, keep the
   one you want at the skill's canonical path, and remove the other.
3. Do **not** delete transaction artifacts blindly. The
   `.staging-<name>-*.tmp` / `.old-<name>-*.tmp` directories and the
   `.swap-<name>-*.json` marker next to the skill are what recovery uses to
   tell "mid-swap" from "nothing happened"; removing the marker while a
   `.old-*` tree still exists can strand the only surviving copy. Back the
   paths up first if you intervene manually.

---

## STM: Proactive Memory Surfacing (Optional)

The **[memtomem-stm](https://github.com/memtomem/memtomem-stm)** package adds a
proxy that sits between your AI agent and other MCP servers. It automatically
recalls relevant memories when your agent uses any tool. STM is distributed as
a separate package; it communicates with memtomem core entirely through the MCP
protocol — no direct code coupling. Enhanced composition is negotiated from
`mem_do(action="version").capabilities`, not inferred from an installed package
version: `context_compose` schema 2 enables scoped Pinned Context composition,
schema 3 additionally preserves adjacent context-window chunks, schema 4
additionally names the retrieval leg's score scale (top-level
`score_scale`/`reranker`, omitted when `retrieved` is empty), and
`candidate_propose` schema 1 independently enables review-first proposals.

### How it works

```mermaid
sequenceDiagram
    participant Agent as AI agent
    participant STM as STM Proxy
    participant FS as File Server
    participant LTM as memtomem (LTM)

    Agent->>STM: fs__read_file("/src/auth.py")
    STM->>FS: Forward request
    FS-->>STM: File content
    STM->>STM: Compress response (save tokens)
    STM->>LTM: "What do I know about auth.py?"
    LTM-->>STM: Related memories
    STM-->>Agent: File content + relevant memories
```

The agent gets both the tool response and your previous notes about the topic — without asking.

### Install

```bash
pip install memtomem-stm
```

For setup, CLI usage, compression strategies, surfacing configuration, and the full tool list, see the [memtomem-stm README](https://github.com/memtomem/memtomem-stm#readme).

---

## Uninstalling memtomem

See [`uninstall.md`](../uninstall.md) for the five-step removal flow: detach the MCP server from each editor, uninstall the Python package, delete `~/.memtomem/`, clean up project-scoped `.memtomem/` and generated rule files, and optionally prune memtomem hooks from `~/.claude/settings.json`.

---
