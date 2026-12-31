# Data, config & the CLI

Back up, restore, and ingest memories; inspect and change settings; and the full `mm` command reference.

[← memtomem Reference](../reference.md)

**On this page**

- [6. Data — mem_export, mem_import](#6-data--mem_export-mem_import)
- [7. Config — mem_stats, mem_status, mem_config, mem_embedding_reset](#7-config--mem_stats-mem_status-mem_config-mem_embedding_reset)
- [CLI Reference](#cli-reference)
- [Moving artifacts between tiers and projects](#moving-artifacts-between-tiers-and-projects)

---

## 6. Data — `mem_export`, `mem_import`

### Backup

> **Experimental** — the bundle format and the restore rules can still change
> without a deprecation window; how a backup made before 0.7.0 (bundle v1–v3)
> that holds project memories should be restored is still open. See
> [Stability](../../../README.md#stability).

```
mem_export(output_file="backup.json")
mem_export(output_file="work-backup.json", namespace="work")
mem_export(output_file="recent.json", since="2026-03-01")
```

`output_file` is a file name, not a path: the bundle is written to
`~/.memtomem/exports/` and the result names the full path. The name may use
ASCII letters, digits, `.`, `_` and `-`; a path such as `~/backup.json` is
refused, and so is an `exports` directory that is a symbolic link. Copy the
bundle elsewhere yourself if you want it there.

Exports chunks with content, metadata, and tags as a JSON bundle, together with
the links between them (`mem_link` relations and the `consolidated_into` edges
that mark a consolidated group) when both ends are in the bundle. Embeddings
are not exported; import computes them again.
Sources that are held because their file is unavailable (missing, unreadable,
or waiting for an availability check) are left out, and the result reports
`N held or pending source(s) omitted`. For a complete backup, restore those
files, re-index them, and export again. Purging them with
`mm gc orphan-sources --apply` deletes their chunks instead; see
[Orphan cleanup](organization-maintenance.md#orphan-cleanup).

Frontmatter in the source files is read as YAML, so an unquoted ` #` suffix
is a comment and not part of the value; see
[Frontmatter and `> tags:` syntax](core-memory-tools.md#frontmatter-and--tags-syntax).

### Restore

```
mem_import(input_file="~/.memtomem/exports/backup.json")                           # skip duplicates (default)
mem_import(input_file="~/.memtomem/exports/backup.json", namespace="imported")
mem_import(input_file="~/.memtomem/exports/backup.json", on_conflict="update")     # overwrite metadata
mem_import(input_file="~/.memtomem/exports/backup.json", on_conflict="duplicate")  # add distinct keys; skip occupied keys
mem_import(input_file="~/.memtomem/exports/backup.json", preserve_ids=True)        # keep bundle UUIDs
```

Import re-embeds chunks using the current model. New exports use memory bundle
v4, preserving scope, project root, validity windows, timestamps, overlap,
and relations. Restore a v4 bundle with 0.7.0 or later: an earlier import
does not check the bundle version, ignores the scope, project and validity
fields, and cannot verify the provenance marker, so upgrade the receiving
install first. Export and import both have a **100 MiB UTF-8 byte limit**
(the Web export answers HTTP 413 above it); use source/tag/namespace/date
filters to split a larger backup.

Validity bounds are preserved exactly, including an inverted interval from
frontmatter (`valid_from` later than `valid_to`). Such an interval remains
empty for temporal search; it does not prevent backup or restore. Bounds must
still be integers within SQLite's signed 64-bit range, or null.

If an older store has negative overlap counts or counts exceeding the chunk's
content length, export bounds those counts to the valid range in the backup
copy and logs the number of corrected chunks. Stored rows and content remain
unchanged.

Malformed JSON, records, or relations reject the **whole bundle before any
embedding or storage write**. Error messages identify a record and field without
printing its value. The successful MCP summary retains `Malformed: 0` for
compatibility. Existing result counters remain available.

**Project restore.** Project rows retain their scope. Register destination
memory directories first, then supply `project_root_map` as an object mapping
an exact original project-root path to the registered destination root. Source
paths below that root move with it; overlapping roots are not prefix rules.
`project_shared` rows require `confirm_project_shared=True` and a privacy scan,
even for a verified self-export. `force_unsafe` cannot bypass that scan.
User/private self-exports retain the local-provenance exemption; changed
namespace/path metadata is scanned separately. Paths and declared scope must
agree. Imported rows never receive a source-write hash from the bundle.

Versions 1–3 remain readable for user memories, including the canonical
`~/.memtomem/memories` directory and configured `indexing.memory_dirs`.
Registered project directories take precedence over these user roots. Other
legacy project-shaped source paths require a v4 re-export, including paths not
registered on this computer. A symlink escaping a known user root does not
inherit its user classification.
Legacy imports report `legacy_metadata_missing`; metadata not present in a
legacy update is retained from the destination row.
Self-relations emitted by older exporters are skipped and counted in
`skipped_relations` for v1–v3 imports. Signature verification uses the original
relation list. New exports omit self-relations and report
`omitted_self_relations`; v4 imports reject them as malformed.
A v1–v3 record whose line range is `0`–`N`, the shape an older
structured-file merge stored, is restored as unmapped (`0`–`0`) and reported as
`legacy_line_ranges_cleared`. Other impossible ranges, and any in a v4 bundle,
are rejected as malformed.

For v4, explicitly declared user records use the indexer's registration rule:
an unregistered `.memtomem` directory remains user scope. Registered project
paths cannot be restored as user records. Outside known user roots, legacy
project-shaped paths require re-export as v4 independently of registration.

An unchanged, locally signed v4 user record restores the scope stored in its
backup, including older virtual policy summaries or notes indexed before
project registration. This exception requires the same canonical source path;
foreign bundles and changed paths do not inherit it. For stale project scope,
register the destination, or on the source installation move the file to the
user tier with `mm context memory-migrate <file> --from <tier> --to user --apply`
and re-export. A forced re-index no longer re-stamps project rows as user; it
holds them until the tier is registered again. Shared restores always require
registered roots and consent.

**Conflict resolution** (`on_conflict`, default `"skip"`) is limited to the
same scope and project:

- `"skip"` keeps matching rows; verified self-imports can repair missing links.
- `"update"` updates metadata on the matched row, preserving its UUID and local
  writer ownership. A conflicting row in another scope/project is refused.
- `"duplicate"` uses fresh IDs for new keys. SQLite's uniqueness constraint
  prevents a second row at an existing content/source/line/namespace key.

`preserve_ids=True` preserves unclaimed bundle UUIDs on new inserts (except in
`duplicate` mode). A foreign bundle restores only relations between newly added
rows; a verified self-export may restore links among existing matching rows.
Its provenance key sidecar is needed to recognize it as local.

On POSIX, a Windows drive or UNC path in a **user** record is refused. On
Windows, a POSIX absolute user path is refused instead of implicitly assigning
it to the current drive. Before importing such a bundle,
manually convert each `source_file` to its local absolute path and restore the
source files there. This applies to v1–v4; re-exporting as v4 alone does not
convert paths. Editing a signed bundle invalidates local provenance and causes
the full privacy scan. `project_root_map` maps project records only and is
required for foreign-platform project roots in either direction.

**This is an index backup, not a source-file backup or continuous sync.** Restore
Markdown/source files separately. `missing_source_files` and
`unavailable_source_files` count unique source paths; warnings are also returned
in the Web/API result. Automatic source checks may hide missing files, and the
next reindex uses the source files as authoritative. Project-local files are
usually gitignored and will not appear in a fresh clone automatically.

Core file export atomically replaces a regular file with owner-private output.
Self-relations are omitted from exports so older stores containing them remain
backuppable. The bundle's `omitted_self_relations` count, export log, and MCP
summary report the omission; other relations and all selected chunks are kept.
A stored `0`–`N` line range is written as unmapped (`0`–`0`) in the backup copy
and counted in the export log; the stored row is unchanged. Any other impossible
stored range refuses the export and names the chunk.
The final destination component must not be a symlink; parent-directory aliases
such as macOS `/tmp` remain supported. Browser search-result CSV, Markdown and
JSON downloads are **reports**, not restore bundles. CSV quotes all cells,
preserves newlines, and prefixes formula-shaped text with a single quote; use
JSON when exact text without that spreadsheet protection is required.

### Live search collections

Use a personal collection to find current material in one connected app. Install
the `collections` extra in both the CLI and MCP server environments (included
in `all`). Credentials are shared by the current OS user through macOS
Keychain, Windows Credential Manager, or Linux Secret Service with an unlocked
login keyring. This supports one account per provider. `mm uninstall` does not
remove these credentials; run `mm collection disconnect <name>` first.

```sh
mm collection connect notion
mm collection connect slack
mm collection list --json
mm collection search notion "deployment checklist"
mm collection search slack "release approval" --json
mm collection disconnect slack
```

**Notion.** Run connect from a terminal with a browser. Authorize your personal
workspace in the browser and return to the terminal. The CLI performs PKCE
authorization through a temporary loopback callback, then checks the search
type with the phrase `memtomem connection check`. Queries use `notion-search`
and require workspace results. Connections exposing legacy mixed-source search
return `unsupported_scope`. Expiring credentials refresh in the OS store.
On a workspace-owned connection with AI search, `notion-search` also searches
connected sources and reports `ai_search`, unless the call passes an exact filter.
Every query therefore carries a creation date filter that matches all pages, as a
precaution that keeps the ordering. Notion does not define which filters count as
exact, and the filter's effect on AI search has not been verified, so what memtomem
relies on is the check of each result after Notion answers. The connection check
refuses a connection that reports `ai_search` before any query of yours is sent. If a
connection later gains AI search and the filter does not keep it on workspace search,
that query reaches those sources before memtomem returns `unsupported_scope`; memtomem
then blocks the connection, so later searches return `unsupported_scope` without
contacting Notion, and `mm collection list` shows that status until you reconnect.
Notion searches run one at a time across the CLI and MCP processes of the same OS user
(they meet in memtomem's runtime directory), so a search waiting for another reads the
block before anything is sent; a search that waits more than 30
seconds returns `busy`. Before each query is sent, memtomem records the search in its
runtime directory, and if that record cannot be made the query is not sent
(`runtime_unavailable`). The record is removed once Notion's answer has been checked,
or when no answer arrived (a timeout, a provider error, a cancelled search). It stays
when the answer came from outside Notion, and also when the process ended before the
answer was checked; either way later searches on that connection return
`unsupported_scope` until you reconnect. A record that cannot be removed refuses later
searches the same way, even after a search that stayed inside Notion. Limits: if the
credential store cannot save the block, the record still refuses searches but
`mm collection list` may show the connection as `connected`, and a reboot or a cleanup
of the runtime directory that removes the record lets the next search be sent. A search whose answer never arrived
cannot be judged, and Notion may still have run it. Processes started before an
upgrade do not take part, so restart running MCP servers after upgrading.
[Notion search tools](https://developers.notion.com/guides/mcp/tools-search-reference) ·
[Notion OAuth](https://developers.notion.com/guides/mcp/build-mcp-client)

**Slack.** Use a workspace-approved internal Slack app or an eligible Marketplace
app. Enable the user OAuth scope `search:read.public` (the older `search:read`
scope is not enough), install or reauthorize the app in the workspace, then enter its OAuth user token at the hidden CLI
prompt. Connect verifies the token and scope. Search uses the Real-time Search
API for public-channel messages. Access to the API depends on workspace and
app eligibility. To replace an expired or revoked user token, run connect again.
[Slack Real-time Search](https://docs.slack.dev/apis/web-api/real-time-search-api/)

**Using MCP.** Configure a local stdio connection to memtomem, either direct or
through the same user's shared daemon socket; HTTP and SSE transports are refused. Both
actions return JSON with the same fields as the CLI. Each search returns up
to ten matches in provider order with a collection name, title or channel,
excerpt when available, and an original URL.

```python
mem_do(action="collection_list")
mem_do(action="collection_search", params={"collection": "slack", "query": "release approval"})
```

A successful search with zero matches returns `"results": []`. Failed searches
return `error` and `code`; on the CLI they exit nonzero. `not_connected` and
`reauth_required` lead to the connect command. `permission_denied` needs a
provider permission or workspace change. `credential_conflict` (Windows) means
the credential store already holds an entry in that collection's slot under a
different user name; you normally meet it while connecting. memtomem leaves it
untouched, so check who owns it in Credential Manager before you reconnect. `rate_limited` includes
`retry_after` in seconds when the provider supplies it. List reports local
credential presence; search verifies current access. Disconnect removes the
local credential. Use the provider’s settings to revoke the upstream grant.

Collection calls bypass local search indexing, history, reranking, result
caching and outgoing webhooks. The MCP client, shell and any intermediate
proxy control their own histories and traces. Use Slack through a client with
appropriate data retention and a direct route that does not cache or record
returned Slack data. For a live verification, search an item you can access,
open the original link, withdraw test access in the provider and repeat the
same query. Confirm the item is gone and inspect the actual client and proxy
retention settings. For local indexed search, use `mm search` or `mem_search`.

### Importing from Obsidian

```
mem_do(action="import_obsidian", params={"vault_path": "~/obsidian-vault", "namespace": "notes"})
```

How Obsidian files are processed:
- **YAML frontmatter**: `tags` are automatically extracted and applied as memtomem chunk tags. Other frontmatter fields are included in the searchable content. The copied file keeps the note's frontmatter and records the import in it as `imported_from` and `original_file` keys; a note whose frontmatter is not a plain YAML mapping is copied with its frontmatter as is and without those keys.
- **Wikilinks**: the import rewrites them as Markdown links in the copied file — `[[target|alias]]` becomes `[alias](target.md)`, `[[target]]` becomes `[target](target.md)`, and an embed `![[target]]` becomes the same kind of link — so search results show the link text and its `.md` target.
- **Heading-based chunking**: Each `##` heading becomes a separate chunk, as in native memtomem files.
- **Output**: Imported files are copied to `~/.memtomem/memories/_imported/obsidian/`.

> For *continuous* sync of an Obsidian vault as your live `memory_dirs` (rather
> than one-shot ingest), see [Multi-device sync § Obsidian as editor](../multi-device-sync.md#obsidian-as-editor-on-top-of-git-transport).

### Importing from Notion

```
mem_do(action="import_notion", params={"path": "~/notion-export.zip", "namespace": "notion"})
```

A page that has YAML frontmatter keeps it, with the import keys added, as for Obsidian.

### Ingesting Claude Code auto-memory

`mm ingest claude-memory` takes a **read-only snapshot** of a Claude Code
auto-memory directory (`~/.claude/projects/<slug>/memory/`) and makes it
searchable under namespace `claude-memory:<slug>`. Unlike the Obsidian/Notion
importers, source files are **not copied** — `source_file` points at the
original absolute path, so the files stay under Claude's control.

```
mm ingest claude-memory --source ~/.claude/projects/<slug>/memory/ --dry-run
mm ingest claude-memory --source ~/.claude/projects/<slug>/memory/
```

How Claude memory files are processed:
- **Namespace**: `claude-memory:<slug>`, where `<slug>` is the directory
  name under `~/.claude/projects/`. Characters outside the namespace
  allowlist are replaced with `_`.
- **Tags**: every chunk gets `claude-memory`. Files matching a known
  prefix also get a type tag: `feedback_*` → `feedback`, `project_*` →
  `project`, `user_*` → `user`, `reference_*` → `reference`.
- **Excluded**: `MEMORY.md` and `README.md` are skipped — the first is a
  table of contents, the second is meta documentation. Indexing either
  would pollute search with a high-score duplicate on every query.
- **Repeat imports**: Like `mem_index`, `mm ingest claude-memory` compares
  content hashes. It reindexes only files whose contents have changed.
- **One-way**: there is no sync back. memtomem never writes to the source
  directory. If you edit a feedback note in memtomem's web UI, Claude's
  auto-memory on disk is unchanged — and vice versa, new Claude memories
  appear only after you re-run `mm ingest claude-memory`.

**Multi-slug discovery**: passing a parent directory instead of a single
`memory/` folder auto-discovers every `<slug>/memory/` underneath:

```
mm ingest claude-memory --source ~/.claude/projects/
```

Per-slug results are printed individually, followed by an aggregate total.

### Ingesting Gemini CLI memory

`mm ingest gemini-memory` indexes a Gemini CLI `GEMINI.md` file. Global
memories live at `~/.gemini/GEMINI.md`; per-project memories sit in the
project root. The Antigravity CLI (`agy`, Gemini CLI's successor) reads the
same `GEMINI.md`, so this command serves Antigravity users unchanged.

```
mm ingest gemini-memory --source ~/.gemini/GEMINI.md --dry-run
mm ingest gemini-memory --source ~/.gemini/
```

- **Namespace**: `gemini-memory:<slug>`. `~/.gemini/GEMINI.md` becomes
  `gemini-memory:global`; a project-root file uses the parent directory name.
- **Tags**: every chunk gets `gemini-memory`.
- **Source**: a single `GEMINI.md` file (or a directory containing one).

### Ingesting Codex CLI memory

`mm ingest codex-memory` indexes a Codex CLI memories directory. The
default location is `~/.codex/memories/`.

```
mm ingest codex-memory --source ~/.codex/memories/ --dry-run
mm ingest codex-memory --source ~/.codex/memories/
```

- **Namespace**: `codex-memory:<slug>`. `~/.codex/memories/` becomes
  `codex-memory:global`; a custom directory uses its name as the slug.
- **Tags**: every chunk gets `codex-memory`.
- **Excluded**: `README.md` is skipped. Hidden files and non-markdown files
  are ignored. Discovery is flat (non-recursive).
- **Delta on re-run**: same content-hash dedup as the Claude ingest.

### MCP ingest action

All three ingest commands are also available as an MCP action:

```
mem_do(action="ingest", params={
    "source": "~/.claude/projects/",
    "source_type": "claude",   # or "gemini", "codex"
    "dry_run": true
})
```

This is useful for agent-driven ingestion without the CLI. Multi-slug
discovery works the same way for `source_type="claude"`.

---

## 7. Config — `mem_stats`, `mem_status`, `mem_config`, `mem_embedding_reset`

> **Tool mode note:** `mem_config`, `mem_embedding_reset`, and `mem_reset` are exposed as individual
> tools only under `MEMTOMEM_TOOL_MODE=full`. The actions themselves stay reachable in `core` and
> `standard` mode through the dispatcher — `mem_do(action="config", params={...})`,
> `mem_do(action="embedding_reset", params={...})`, `mem_do(action="reset", params={...})` — and the
> CLI equivalents are `mm config`, `mm embedding-reset`, and `mm reset`.

### `mem_stats` / `mem_status`

```
mem_stats()
→ Stored chunks: 444 (held and pending sources included), Stored sources: 104, Storage: sqlite

mem_status()
→ Storage: sqlite, DB path: ~/.memtomem/memtomem.db
  Embedding: ollama/bge-m3 (1024d), Top-K: 10, RRF k: 60
  Total chunks: 444, Source files: 104
```

`mem_status(project_dir="/abs/path")` adds a last section that says which registered
project that directory belongs to. It changes nothing. The project workflows use it to
name the project of a linked git worktree:

```
Project for directory
---------------------
project_dir: /work/trees/topic
project_root: /work/repo
relation: linked_worktree
project_slug: repo
server_project: same
```

`relation` is `root`, `linked_worktree` (the top of a worktree of that project's repository),
`inside` or `none`. `project_root` is `none` without a project and `unknown`, with a `reason`,
when a worktree list cannot be read. `server_project` is `same`, `none`, or `different (<root>)`
when this server's project-scoped calls use another project, and `unknown`, with a `reason`,
when the server cannot tell its own.

When configuration drift is detected (most commonly an embedding
dimension mismatch between the DB and the runtime config), `mem_status`
appends a `Warnings` block whose entries follow a stable schema so
uptime probes and dashboards can pattern-match on the keys:

| Key | Description |
|-----|-------------|
| `kind` | Open enum; current values include `embedding_dim_mismatch`, `config_section_rejected` (a `config.json` or `config.d/` section that failed validation and was ignored; see [External edits](../configuration.md#external-edits-while-the-web-ui-is-running)), `config_file_unusable` (a whole file that could not be read or is not a JSON object), `tokenizer_fallback` (a `kiwipiepy` backend tokenizing, or about to tokenize, as `unicode61`), `tokenizer_switch_pending` (`search.tokenizer` differs from the tokenizer the server's backend is set to), `keyword_index_tokenizer_mismatch` (the store's keyword index was [written with a tokenizer](../configuration.md#rebuild-the-keyword-index) other than the one this process uses; not shown beside `tokenizer_fallback`), `keyword_index_tokenizer_unknown` (search uses a `kiwipiepy` whose version is known, and the store has keyword rows but no record of what wrote them; not shown beside another tokenizer entry) and `keyword_index_no_prefix_index` (a store of 10,000 chunks or more whose keyword index has no [prefix index](../configuration.md#prefix-index-of-the-keyword-table)). Consumers must tolerate unknown kinds. |
| `stored` / `configured` | Present for embedding-mismatch entries; echoes the DB vs runtime provider/model/dimension. |
| `chunks` | Present for embedding-mismatch and `keyword_index_no_prefix_index` entries; chunk rows in the store. |
| `configured` / `active` | On tokenizer entries: `search.tokenizer`, and the backend's effective tokenizer when the report was collected — the tokenizer it is set to, except `unicode61` once a `kiwipiepy` backend has fallen back in that process. |
| `recorded` | On `keyword_index_tokenizer_mismatch` only: the tokenizers that have written to the keyword index since it was last empty or rebuilt. `kiwipiepy` comes with its minor version, such as `kiwipiepy 0.26`, or without one if it is not known. |
| `live` | On `tokenizer_switch_pending` only: the tokenizer the backend is set to; the warning is emitted when it differs from `configured`. |
| `vectors` | Present for embedding-mismatch entries; raw `chunks_vec` rows the reset drops, orphans included (`0` when the table is absent, `null` when the count is unavailable). |
| `detail` | Optional human-readable context; for embedding-mismatch entries, what the reset destroys and whether `mm index --force <path>` must follow. |
| `fix` | Remediation: a command (e.g. `mm embedding-reset --mode apply-current`) or steps in prose. |
| `doc` | Optional relative path into `docs/guides/` with more detail or the full remediation flow (e.g. [`configuration.md#reset-flow`](../configuration.md#reset-flow)). |

### `mem_config` — View and modify settings

```
mem_config()                                         # show all settings
mem_config(key="search.default_top_k")               # read one value
mem_config(key="search.default_top_k", value="20")   # runtime-only change (default)
mem_config(key="search.default_top_k", value="20", persist=True)  # persist to config.json
```

Key settings:

| Setting | Default | Description |
|---------|---------|-------------|
| `search.default_top_k` | `10` | Search result count |
| `search.enable_bm25` | `true` | Keyword search (exact word match) |
| `search.enable_dense` | `true` | Meaning search (similar concepts) |
| `search.rrf_k` | `60` | Result merging balance (higher = smoother) |
| `indexing.max_chunk_tokens` | `512` | Max tokens per chunk |
| `indexing.min_chunk_tokens` | `128` | Short chunk merge threshold |
| `decay.enabled` | `false` | Time-based score decay |
| `mmr.enabled` | `false` | Result diversification |
| `namespace.enable_auto_ns` | `false` | Auto-derive namespace from folders |

### `mem_embedding_reset` — Resolve model mismatch

**MCP:**
```
mem_embedding_reset()                       # check status (default)
mem_embedding_reset(mode="apply_current")   # reset DB to current model (needs `mm index --force`)
mem_embedding_reset(mode="revert_to_stored") # switch runtime to match DB, re-deriving the stored model's CPU profile and chunk budget
```

**CLI:**
```bash
mm embedding-reset                          # check status (default)
mm embedding-reset --mode apply-current     # reset DB to current model (needs `mm index --force`)
mm embedding-reset --mode revert-to-stored  # show stored settings and recovery instructions
```

CLI `revert-to-stored` is guidance only: it does not change embedding settings
or a running server. For a persistent correction, update
`embedding.provider/model/dimension` in `~/.memtomem/config.json` and the
reported `embedding.max_sequence_tokens`, check environment overrides and
policy settings, restart affected servers, and verify with CLI `status`.
The MCP call changes only the runtime of the server handling it and does not
persist settings. It rebuilds the embedding settings the way startup does:
values you set yourself are kept, and values the previous model generated,
such as threads, ONNX batch size and the chunk token budget, are derived again
for the stored model. It refuses before changing anything when a setting you
keep does not fit the stored model, such as a quantized `onnx_variant` under
MiniLM or an explicit `chunk_model_tokens` above E5's 512, or when the kept
ONNX variant differs from the variant used to build the stored vectors. See
[the reset flow](../configuration.md#reset-flow).
CLI `status` and `revert-to-stored` do not write or migrate `config.json`, but
all modes initialize storage and may create or initialize the database.

---

## CLI Reference

The complete v0.8.0 top-level command catalog is grouped below, with `setup`,
which is new since that release. Run `mm
<command> --help` for its subcommands and flags.

| Area | Top-level commands |
|---|---|
| First use and core memory | `setup`, `init`, `status`, `add`, `index`, `search`, `recall`, `memory`, `mem`, `pinned`, `review` |
| Configuration and lifecycle | `config`, `embedding-reset`, `warmup`, `version`, `upgrade`, `daemon`, `reset`, `purge`, `gc`, `uninstall`, `doctor` |
| Organization and automation | `tags`, `agent`, `session`, `activity`, `schedule`, `watchdog` |
| Retrieval quality | `quality` |
| Import and synchronization | `collection`, `ingest`, `context`, `wiki`, `sync-doctor` |
| Interfaces and utilities | `why`, `web`, `shell`, `serve` |

For CI, use the exit code of `mm status --json` first. A successful report
exits 0. A failure the command recognizes still prints JSON, a single
`{"error": "..."}` object, and exits 1. That covers a missing configuration,
any failure while opening storage, a memtomem storage, configuration or
embedding error, and a SQLite error caused by the environment once the database
is open: a locked, read-only or unreachable database, or a full disk. Anything
else, including a SQL error in memtomem's queries after the database is open,
exits non-zero with a plain error on stderr and no JSON.

The other commands that open storage answer the same failures the same way
under `--json` or `--format json`: `search`, `recall`, `index --flush` and
`--debounce-window`, `mem rescan`, `watchdog status` and `run`, `session
start`, `list` and `events`, `agent search` and `list`, `quality cases` and
`replay`, `pinned list` and `schedule list`, and so does `pinned compose`,
whose only output is JSON. `mm add --json`, `mm purge --json` and
`mm session end --json` answer `{"ok": false, "reason": "..."}` instead, the
failure form of their `{"ok": true, ...}` acknowledgement.

`mm session events --json` with no session prints `{"error": "no_session"}`
and exits 1. `mm activity log --json` prints `{"ok": false, "reason": ...}`
and exits 1 for `invalid_meta` and `write_failed`, but exits 0 for
`no_active_session`, which is a skip rather than a failure. Without `--json`,
`mm activity log` prints nothing on stdout and exits 0 when there is no
session or the write fails, so a hook that calls it never fails; a failed
write leaves one warning on stderr naming the error, without a traceback.
`mm quality
experiment` keeps its own contract: an input, configuration or storage
failure exits 2 with a message that names only the failure's type.

`mm serve` runs the MCP server over stdio, for clients that launch the
distribution's console script rather than a dedicated one. `memtomem-server` is
the dedicated entry point and stays supported — it is the one to use for network
transports, whose flags live only there.

`memtomem-server --shared NAME`, or `mm serve --shared NAME`, lets several MCP
clients share one engine (one store writer, one file watcher, one embedding
model) on POSIX. Nothing is shared without it. The first session starts the
daemon NAME and later sessions join it. A session joins only when it matches the
daemon on: the `MEMTOMEM_*` and `LANGFUSE_*` variables after `.env`, the tool mode
and extra tools, `HOME`, the store path, and the installed package (prefix,
location, version). Otherwise, and on Windows, it runs as a standalone server, and
`mem_status` shows `Shared daemon: NAME not joined (<reason>)`, naming what
differs but no value. A joined session uses the daemon's live configuration.
Other inputs, such as proxy and TLS variables, `FASTEMBED_CACHE_PATH` and Hugging
Face variables, are not compared: giving sessions one name asserts that they want
the same server. After editing an editable install, or replacing the store file
(restoring a backup, for example), run `mm daemon stop NAME`: a running daemon
keeps the code and the file it opened. A joined session ends when its daemon goes
away (exit 1, no reconnect), and when more than 32 MiB is waiting in either
direction, daemon output the client has not read or client input the daemon has
not taken (exit 1).
`memtomem-server --daemon NAME [--idle-timeout S]` runs a daemon in the
foreground with your environment (idle timeout 600 s by default, `0` never). A
daemon a session starts logs to `daemon-NAME.log` in the runtime directory.
[Share one server between sessions](../shared-daemon.md) walks through turning
it on, the reasons a session does not join, and stopping a daemon.

`mm` is a shorthand alias for `memtomem`. All commands support `-h` and `--help`.

```bash
# Setup
mm init                                # preset picker; `--advanced` opens the full 10-step wizard (b: back, q: quit)
mm mem init                            # opt this project into project-tier memory: creates .memtomem/memories.local/ and registers it (run from the project root; needs a .git, and refuses unless Git ignores the directory and tracks no spelling alias of it under .memtomem)
mm mem init --scope project_shared --confirm-project-shared   # same for the shared tier, which needs .git or pyproject.toml (memories written there land in git-tracked files)
mm mem init --scope project_shared --entry-files --confirm-project-shared   # also keep one file per shared memory in this repository, so branches merge (see the team guide)
mm mem init --dry-run                  # report the root, tier, registration and .gitignore state without writing (--json for one object)
mm mem rescan --scope user             # read-only privacy re-scan of stored user-scope chunks (exit 1 on findings)
mm mem rescan-files                    # read-only scan of historical imported/fetched/session files

# Core (daily use)
mm search "deployment"                 # hybrid search (keywords + meaning)
mm search --as-of 2024-Q3 "deploy"     # temporal-validity query (date-only or YYYY-QN)
mm index ~/notes                       # manual one-shot index (seed pre-existing files)
mm index                               # no PATH: walks the current directory and says so on stderr
mm index --debounce-window 5 PATH      # record PATH; drain entries silent ≥5s (hook callers)
mm index --flush                       # synchronously drain queue (correctness primitive)
mm index --status                      # snapshot queue depth + oldest entry
mm add "note" --tags "tag1"            # add a memory (--json prints a machine-readable write ack)
mm add "note" --namespace shared       # pin the write namespace; default is the active session's agent scope
mm recall --since 2026-03-01           # recall by date (Validity column shown when chunks have valid_from/valid_to)

# Configuration
mm config show                         # view all settings
mm config set search.default_top_k 20  # change a setting
mm config unset mmr.enabled            # drop a pinned override
mm embedding-reset                     # check/resolve embedding model mismatch
mm embedding-reset --mode apply-current --yes  # non-interactive; --yes only skips the prompt
mm index --force <path>                # required after apply-current — it drops every vector
mm reset                               # delete all data and reinitialize the DB (refuses while the server or web UI is running)
mm reset --yes                         # skip confirmation prompt (safety gates still apply)
mm reset --backup                      # snapshot the DB to <db>.pre-reset-<ts>.bak before wiping
mm reset --force                       # bypass only the stale pid/web/DB-lock heuristics (not registry or barrier evidence)
mm reset --json                        # emit a machine-readable ack instead of prose (also on mm add / mm purge)
mm upgrade                             # uv-tool installs: on POSIX stop every MCP server and Web UI, reinstall, then recycle respawns
mm upgrade --version 0.8.0 --dry-run  # preview an exact uv-tool reinstall (also: --grace, --extras, -y/--yes, --json)
# upgrade re-passes the extras in uv's tool receipt; if it is missing or unreadable, --dry-run shows "Extras: none detected" — pass --extras (e.g. all or onnx,web)
# upgrade --json: dry runs add inventory_complete/warnings; a post-install partial failure adds cleanup_complete:false
# when the first inventory refuses, a dry run's JSON would_kill/would_remove are empty; on macOS and Linux the text plan lists detected server and Web UI locks as not stopped
# upgrade refuses while a Web UI started through the memtomem-web entry point runs (it has no pid lock to stop it by); stop it first
# warnings is additive on Windows, where processes are never killed automatically; db_lock_warning still requests a manual restart
# upgrade signals each process once: a shared daemon holds two lock files (its name's and its store's) and both are cleaned
mm serve --shared NAME                 # join (or start) the shared daemon NAME; a session that cannot join runs standalone and mem_status says why
mm daemon status                       # list shared daemons (POSIX): name, pid, start time; exit 0 if one runs, 3 if none, 1 if they cannot be listed
mm daemon status NAME --json           # one daemon as {"daemons": [...], "count": N}; a listing failure prints {"error": "..."} and exits 1
mm daemon stop [NAME]                  # SIGTERM, then SIGKILL after --grace (default 5 s); no NAME stops every running daemon and ends their sessions
# a stopped daemon skips its session drain and WAL checkpoint, as mm upgrade does to a server; SQLite recovers the WAL on the next open
# mm reset and mm uninstall refuse while a daemon runs and name it with the mm daemon stop command

# Tags — bulk tag maintenance (mutations are dry-run unless --apply; --yes skips the prompt)
# held sources (missing, pending, or redaction-refused) are left out of the counts and the writes
# the files are not edited: the next index pass over a file can replace tags changed only in the index with the file's tags
mm tags list                           # list every tag with its chunk count
mm tags rename old new --apply         # rename a tag across all visible chunks
mm tags merge a b --into c --apply     # fold tags a, b into c
mm tags delete stale --apply           # drop a tag from all visible chunks

# Retrieval quality — promote labeled search runs into eval cases, then replay
# them to measure retrieval quality and compare two retrieval profiles.
# Reports are deterministic JSON and carry no result content or absolute paths.
mm quality promote <run_id> --name q1  # promote a labeled search run into a durable eval case
mm quality cases                       # list eval cases (--status active|archived, --format table|json)
mm quality show q1                     # show one case with its labels
mm quality status q1 archived          # archive/reactivate a case
mm quality export --out cases.json     # export a portable case-set envelope (--case to select)
mm quality import cases.json           # import a case-set envelope (--replace to overwrite by case_id)
mm quality replay --out base.json      # replay cases into a deterministic report (--as-of pins time; --format table|json)
mm quality compare base.json cand.json # diff two replay reports (--fail-on-regression opts into a blocking gate)
mm quality gate base.json cand.json --policy policy.json  # gate a comparison against a policy file: exit 0 pass / 1 violation / 2 bad input
mm quality experiment --baseline base-profile.json --profile cand-a.json --profile cand-b.json  # replay a baseline + candidate profiles against one case set; --policy gates each candidate (exit 0/1/2), --as-of pins time. Never selects a winner.
# A committed CI fixture + required gate lives in tools/quality-gate/ (see its README to refresh the baseline).
# A retrieval profile is a portable, non-secret JSON document naming ranking knobs (search/decay/mmr/rerank/…); an omitted knob takes the package default, so set enable_dense:false explicitly for a BM25-only profile.

# Multi-agent memory — per-agent scopes (see the MCP server's multi-agent workflow)
mm agent register planner --description "research agent"  # register an agent id (optional --color)
mm agent list                          # list registered agents (--json for scripting)
mm agent search "deploy" -a planner    # search that agent's scope + shared (--no-include-shared, --shared-namespace shared:<project>, --top-k, --format); without -a the active session supplies the agent, and --no-include-shared then needs one of the two
mm search "deployment" --json          # same as --format json; every item carries chunk_id (canonical UUID) — the capture path for the command below
mm agent share <chunk_id> --target shared    # copy a chunk into the shared scope (default target: shared)
mm agent migrate                       # migrate legacy agent records into the registry (--dry-run to preview)

# Pinned Context — agent-specific blocks use --agent-id (or -a).
# The legacy --agent spelling remains accepted without a warning.
mm pinned set response-style --agent-id planner --content "Prefer concise answers."
mm pinned list --agent-id planner

# Wiki — host-global canonical library (~/.memtomem-wiki); ADR-0008 / ADR-0027
# Author, check, and commit canonical artifacts here, then project them into a
# project with `mm context install`. The wiki is GLOBAL; install/status are
# project-scoped and need a git or pyproject project root.
mm wiki init                           # create ~/.memtomem-wiki (writes a README documenting the layout)
mm wiki list                           # list canonical assets (--type skills|agents|commands)

# Minimal first asset (canonical-only) — empty wiki to installed project copy:
mm wiki skill new <name>               # scaffold skills/<name>/SKILL.md (exact, case-sensitive filename; --editor opens $EDITOR)
mm wiki skill lint <name>              # CI gate — exits non-zero on errors
mm wiki skill commit <name> --canonical   # ONE isolated commit of just the canonical path
                                       # (bare `commit <name>` defaults to --canonical while no vendor overrides exist)
cd <your project>                      # wiki is global; install/status are project-scoped
mm context install skill <name>        # snapshot the wiki asset (at HEAD; commit-true — refuses if the asset has uncommitted wiki changes)
mm context update skill <name>         # re-snapshot at HEAD (commit-true — refuses if the asset has uncommitted wiki changes; --all, --force, --yes)
mm context status                      # installed wiki assets + drift (reads the CURRENT project)
mm wiki skill promote <name>           # project_shared Store → new Wiki asset + isolated commit (privacy-scanned)
mm context adopt skill <name>          # lockfile-track Store bytes only when they match Wiki HEAD exactly

# Add-on — seed a vendor override (only when a runtime needs a divergent render):
mm wiki skill override <name> --vendor claude --editor  # writes overrides/claude.md (+ .bak under --force)
mm wiki skill diff <name> --vendor claude               # canonical render vs this vendor override (--vendor required)
mm wiki skill commit <name> --vendor claude             # override-only commit (add --canonical only for a combined commit)

# Back up / sync the wiki across machines (it is a normal git repo — no new sync protocol):
mm wiki remote git@github.com:you/memtomem-wiki.git    # configure the 'origin' backup remote (no arg = show it)
mm wiki push                                           # back up: git push origin <branch>
mm wiki pull                                           # sync down: git pull origin <branch>
mm wiki init --from <url>                              # restore onto a fresh machine (one-time clone)

# Notes:
#   - commit only records files that already exist on disk (create canonical / seed override first)
#   - `mm wiki <type> commit` makes ONE isolated commit of the selected paths; it never
#     sweeps unrelated staged changes (no `git add . && git commit`)
#   - agents/commands mirror skill: `mm wiki agent ...`, `mm wiki command ...`
#   - push/pull are thin git wrappers: they surface git's own errors and own no conflict
#     resolution — resolve merge conflicts / divergent histories with ordinary git, and avoid
#     embedding credentials in the remote URL (prefer SSH keys or a git credential helper)

# Agent context push/pull
mm context detect                      # find agent config files
mm context init                        # create unified context.md (project_shared default)
mm context init --scope user           # seed user-tier canonical (~/.memtomem/{agents,skills,commands}/)
mm context init --scope project_local  # seed gitignored draft tier + auto-append .gitignore
mm context init --scope project_shared --confirm-project-shared       # Gate B: explicit opt-in
mm context init --include=agents --scope user --force-unsafe-import   # bypass Gate A on existing leaks
mm context init --include=skills --only my-skill   # pull ONE named runtime artifact (skips context.md + dir seeding)
mm context generate --agent all        # generate all agent files
mm context generate --include=agents --label production # generate files using the 'production' labeled snapshot (agents/commands only)
mm context diff                        # check sync status
mm context rescan --scope project_shared  # read-only privacy scan of canonical artifacts in one explicit tier
mm context status                      # installed wiki assets + their drift state (read-only)
mm context status --all-projects       # aggregated drift across enrolled on-disk projects (read-only; same data as GET /api/context/status-all)
mm context sync                        # push context.md → agent files (project_shared default); no artifact kind
mm context sync --include=skills       # push skills only; CLAUDE.md / AGENTS.md etc. are left as they are
mm context sync --include=agents,commands,skills --scope user   # fan out from ~/.memtomem/... → ~/.{claude,gemini,codex,kimi-code}/... (Codex skills → ~/.agents/skills; commands go to Claude and Gemini only)
mm context sync --include=skills --scope user --force-unsafe   # bypass Gate A on a reviewed false positive (user/project_local only; project_shared hard-refuses)
mm context sync --include=skills --scope project_local   # NO_FANOUT skip (no runtime per ADR §3)
mm context sync --include=agents,commands --label production # push using the 'production' labeled version (agents/commands only)
mm context sync --all-projects --yes   # batch over every enrolled on-disk project (project_shared only, ADR-0025)
mm context sync --runtime claude --include=skills   # fan out to ONE runtime only (repeatable; default all; skills/agents/commands only)
mm context pull agents my-agent        # PREVIEW what a Pull would land in the Store, per runtime candidate (read-only, source-selectable)
mm context pull agents my-agent --diff # preview + unified diff of the would-land content vs the current Store
mm context pull agents my-agent --from gemini --apply --scope project_shared --confirm-project-shared # pull ONE runtime's copy; --from disambiguates divergent candidates (ADR-0030 §5). Gate B: --yes alone is refused (#2318)
mm context pull skills my-skill --overwrite --apply  # replace a Store-owned skill; the current tree is snapshotted into versions/ first (ADR-0030 §10)
mm context generate --include=settings # merge hooks → ~/.claude/settings.json
mm context diff --include=settings     # check hook sync status
mm context update skill <name> --force-head  # deliberately follow older/divergent Wiki HEAD; use --force separately for local edits

# Context Versioning (ADR-0022)
mm context version create agents my-agent --note "stable"          # snapshot the current working canonical as a new immutable version
mm context version promote agents my-agent --to production --version v1 # move a label pointer (e.g. production) to a specific version (e.g. v1)
mm context version delete-label agents my-agent production         # drop a label pointer (absent label = no-op; 'latest' is reserved)
mm context version list agents my-agent                            # list all versions and label pointers for an artifact
mm context version enable agents my-agent                          # adopt a flat-layout artifact into directory layout so it can be versioned

# Multi-project registry (same registry the web portal manages)
mm context projects list               # discovered scopes: scope_id, health, enrollment
mm context projects list --json        # same fields as GET /api/context/projects
mm context projects add ~/work/proj --label "My Project"  # register (idempotent)
mm context projects pause <scope_id|path>   # exclude from --all batches / web Push
mm context projects resume <scope_id|path>  # re-include
mm context projects remove <scope_id|path>  # unregister (project files untouched)

# Cross-project / cross-tier transfer (ADR-0023; see "Moving artifacts" below)
mm context copy agents foo --to project_local                  # tier copy inside this project (dry-run preview by default)
mm context move agents foo --to project_shared --apply --confirm-project-shared  # tier move; git-tracked landing needs the extra flag
mm context copy agents foo --to-project <scope_id> --apply     # copy to another registered project, keeping the source tier
mm context copy agents foo --to-project ~/work/other --as foo2 --apply  # path destination (CLI-only consent valve) + renamed copy
mm context copy mcp-servers pg --to-project <scope_id> --apply --confirm-project-shared  # copy one MCP server definition
mm context move agents foo --from user --to project_local --apply       # --from disambiguates a multi-tier source

# Sharing one artifact off this machine as a file (ADR-0037)
mm context export skills my-skill --out ~/my-skill.json      # pack one artifact; refuses if it carries a secret
mm context export agents foo --out ~/foo.json --no-versions  # drop frozen history (versions/ + versions.json together)
mm context import ~/foo.json --to project_local              # dry-run preview by default
mm context import ~/foo.json --to project_shared --apply --confirm-project-shared  # git-tracked landing
mm context import ~/foo.json --to project_local --apply --as foo2  # land under a different name

# Note: cursor / codex / copilot fold ## Rules + ## Style into a single block;
# `generate` warns on stderr when both sections are populated. context.md is
# the source of truth — edit there, not in generated files.
#
# `--scope` semantics (ADR-0011 PR-E2 init / PR-E3 sync):
#   user            → seeds ~/.memtomem/{agents,skills,commands}/; init pulls from
#                     ~/.claude/agents, ~/.gemini/agents, ~/.claude/skills, etc.;
#                     push fans canonical out to those same runtime roots.
#   project_shared  → seeds <proj>/.memtomem/{agents,skills,commands}/; pulls
#                     from <proj>/.claude/agents etc.; git-tracked. Requires
#                     --confirm-project-shared when --scope is explicit on init.
#   project_local   → seeds <proj>/.memtomem/{agents,skills,commands}.local/;
#                     auto-appends .memtomem/*.local/ + .memtomem/.staging/ to
#                     <proj>/.gitignore (idempotent). No runtime fan-out
#                     by design (ADR §3) — nothing to pull or push.
#
# Gate A on `init --include=...` pull path: every source file is re-scanned
# for secrets via enforce_write_guard. user / project_local destinations
# can bypass with --force-unsafe-import (audit-logged); project_shared
# destinations hard-refuse on any hit (no force bypass available).
#
# Gate A on `sync` write path (PR-E3): same per-file scan. user /
# project_local destinations skip-and-warn on hits with PRIVACY_BLOCKED, or
# bypass with `--force-unsafe` (audit-logged) for a reviewed false positive
# — the fan-out mirror of init's `--force-unsafe-import` (#1386). project_shared
# destinations raise ClickException regardless of the flag (ADR §5: git history
# is forever), with a remediation hint pointing at `mm context migrate` (PR-E4)
# for moving the artifact to a writable tier first. Skills fan-out uses
# staging-dir-first scan + atomic os.replace promote so a blocked push leaves
# the existing dst tree unchanged.
#
# Gate A on `sync --include=settings` (#3343): the canonical
# .memtomem/settings.json is git-tracked for every hooks.target_scope, so
# a hit anywhere in it raises ClickException before any runtime settings
# file is written, at every tier; `--force-unsafe` does not apply. If the
# canonical turns secret-bearing while the sync runs, files already written
# stay written and the remaining targets report `error`.
#
# Web Context Gateway missing-canonical remediation:
#   project_shared → web Pull can initialize from detected runtime files;
#                    CLI bootstrap requires explicit git-tracked-tier confirmation.
mm context init --include=agents,commands,skills --scope project_shared --confirm-project-shared
mm context sync --include=agents,commands,skills --scope project_shared
#
#   user           → web UI is read-only for user-tier canonical operations.
mm context init --include=agents,commands,skills --scope user
mm context sync --include=agents,commands,skills --scope user
#
#   project_local  → gitignored draft tier; push reports no runtime fan-out.
mm context init --include=agents,commands,skills --scope project_local
mm context sync --include=agents,commands,skills --scope project_local

# Sessions & activity
mm session start                                              # start a tracked session
mm session start --idempotent --agent-id claude-code          # resume active session for that agent (SessionStart hooks)
mm session start --idempotent --auto-end-stale 24h            # additionally close any active session older than 24h first
mm session end                                                # end session with auto-summary
mm session list                                               # list sessions
mm session events <id>                                        # show events for a session
mm session wrap -- CMD                                        # wrap a command with session lifecycle
mm activity log                                               # log agent activity event
# Scripting: start/end/list/events/log support --json (see CONTRIBUTING.md → CLI output convention)
# Write routing: `mm session start --agent-id X` sends subsequent `mm add` writes to
# `agent-runtime:X` (override per call with `mm add --namespace`, or read them back with
# `mm search -n agent-runtime:X`). A session started without `--agent-id` binds no agent
# and leaves writes where they were. Other CLI writers (`mm index`, importers) do not
# inherit the session scope.

# Health
mm watchdog status                     # show latest health check results
mm watchdog run                        # run all health checks immediately
mm watchdog history <check>            # show historical results for a check

# Ingest (cross-tool memory import)
mm ingest claude-memory --source PATH  # index Claude Code auto-memory
mm ingest gemini-memory --source PATH  # index Gemini CLI memory
mm ingest codex-memory --source PATH   # index Codex CLI memory

# The reason behind code (see ../why.md)
mm why "why is ..."                    # memories, and commits whose messages match

# Utilities
mm shell                               # interactive REPL
mm web                                 # launch Web UI (prod surface)
mm web --dev                           # Web UI with opt-in maintainer pages
```

`mm mem init --dry-run` reports the state it finds. It does not predict a later run, which checks
everything again. It exits 0 whenever it prints a report, including one with a `refusal`, and 1 when
the configuration cannot be read or does not load (`--json` then prints `{"error": ...}`). A script that asks before
running the command should:

1. Run `mm mem init --dry-run --json --scope <scope>`. Stop on a non-zero exit, output that is not
   one JSON object, or a `refusal`. With `ready` true the tier directory, the marker and the registration are already in place.
2. Show the report, including `project_root`, `tier_dir` and `config_path`, and ask. Ask for
   `project_local` too, where `needs_confirmation` is always false.
3. After a yes, run the dry run again in the same shell with the same scope, adding
   `--confirm-project-shared` only if the answer authorized it. Stop on anything step 1 stops on, on
   `needs_confirmation`, or if `scope`, `project_root`, `tier_dir` or `config_dir_resolved` changed.
4. Run the same command without `--dry-run --json`.

The `tier_protected` refusal means that the tier, registered already or not, or another directory
that registering would newly save overlaps an
[`indexing.read_only_memory_dirs`](../configuration.md#read_only_memory_dirs--index-it-never-write-it)
entry. Its message names both. An overlap with an entry in use is reported first, so a configuration
that would not load without an environment variable can show up only after that overlap is gone.

A field that was not looked at because of a `refusal` is `null`. `registered` is the membership a
run decides on: the list saved in `config.json`, or, when none is saved there, the list `config.d`
fragments and environment variables give. `ready` means the tier directory, the `.gitignore` marker
and the registration are already in place. It does not check that the rest of the configuration is valid, or that the
server uses the tier: `MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS` replaces the saved list there, so
confirm with `mem_status`. `gitignore` set to `present` means the file contains the marker text, not
that Git ignores the tier. A run for `project_local` runs two Git checks before it registers:
it asks `git check-ignore` whether the tier directory is ignored (verifying Git's working tree
is the project root), and checks the Git index (`git --icase-pathspecs ls-files` under
`.memtomem`) for tracked files under another spelling that aliases the tier directory on the
filesystem (without following links, so Windows 8.3 short names such as
`MEMTOM~1/memories.local/...` and NTFS junctions pointing to the tier are not covered). It
stops if either check fails — including when `git check-ignore` succeeds on a
case-insensitive filesystem while a tracked alias exists, or when Git cannot answer; `--dry-run`
runs neither Git check, so it can report `ready` for a project where a run stops for either
reason. A real run that gets as far as registration takes the config lock, so it creates
`~/.memtomem/` and `~/.memtomem/.config.json.lock` when absent, even when the report said
`ready`.

Quality replay reports include additive `evaluation.status` and sorted
`evaluation.reasons` (stable reason codes with affected-case counts). Reasons
can overlap. `complete` includes genuine zero-score misses; `partial` excludes
some cases and warns; `unavailable` means all selected cases were excluded;
`empty` means no cases were selected. Partial and empty replays exit 0. An
unavailable replay writes the full JSON/`--out` artifact before exiting 2.
Table and Web aggregates show n/a when nothing was evaluated. Numeric JSON
aggregates and schema version 1 remain compatible. MCP returns the same report,
and Web keeps HTTP 200 so per-case diagnostics remain accessible.

`dense_exhaustive_limit` identifies the deterministic SQLite dense scan limit
(currently 4,096 vectors). Use a smaller evaluation store within the limit.
Ordinary non-exhaustive search is not equivalent evaluation evidence. This
reporting change does not alter experiment command output or exit policy.

Install the CLI: `uv tool install --python 3.12 'memtomem[all]'` (PyPI) or `uv run mm ...` (source).
The PyPI command requires a copy of Python 3.12 that uv can find or download.
For troubleshooting, see [Getting Started](../getting-started.md#prerequisites).
All commands support `-h` and `--help`.

---

## Moving artifacts between tiers and projects

> New to the Store → Push → Runtime model? Start with the
> [Context Gateway](../context-gateway.md) walkthrough; this section covers the
> transfer verbs.

Three verbs share the transfer engine (ADR-0023). Pick by what should
happen to the source:

| | `move` | `copy` | `migrate` |
|---|---|---|---|
| Source afterwards | consumed; its stale runtime fan-out is cleaned (divergent files get a `.bak` snapshot first) | untouched | consumed (`--to` is the within-project move alias) |
| Cross-project (`--to-project`) | yes | yes | no — within-project only |
| Renamed copy (`--as`) | no | yes | no |
| flat→dir layout adoption | no | no | yes (its original job, `--to` omitted) |
| MCP server definitions (`mcp-servers`) | no | yes (cross-project only) | no |

Shared rules for all three verbs, except the flat→dir adoption (`migrate`
without `--to`) and `migrate memory`: destination collisions always refuse (no
`--force` valve); destination runtime fan-out is **not** generated —
the result prints the exact follow-up `mm context sync` command (for
`mcp-servers`, `cd <dst> && mm context sync --include=mcp-servers
--scope project_shared`, with web Push as an equivalent option), except for a
`project_local` destination, which has no runtime fan-out; a
`project_shared` landing runs the privacy scan (Gate A,
no bypass) and requires `--confirm-project-shared` with `--apply`;
default is always a dry-run preview.

### Cross-project walkthrough

```bash
# One-time: register the destination so it has a scope_id (or pass a
# filesystem path to --to-project — typing a path is the consent valve
# for unregistered destinations, CLI-only).
mm context projects add ~/work/other-proj --label "Other"
mm context projects list                  # → p-1a2b3c4d5e6f  Other  ok

# Preview, then execute. --to omitted keeps the source tier.
mm context copy agents reviewer --to-project p-1a2b3c4d5e6f
mm context copy agents reviewer --to-project p-1a2b3c4d5e6f --apply --confirm-project-shared

# The result names the follow-up — destination fan-out is push's job:
cd ~/work/other-proj && mm context sync --include=agents --scope project_shared
```

A paused destination refuses (`mm context projects resume <scope_id>`
re-enables it), and a cross-project destination must already be a
memtomem project (`mm context init` there first).

### No MCP tool

`move` and `copy` run from the CLI or the web transfer route, and `migrate`
from the CLI; none has an MCP tool. A transfer can land in the user tier, from
which a user-scope `mm context sync` that names its kind in `--include` copies it
into the agents' own configuration, and a consent flag an agent passes as a tool argument is not the
person's consent. An agent with a shell runs the `mm context` command instead,
which goes through the client's own command approval.

---
