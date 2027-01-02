# Configuration Reference

memtomem resolves supported user settings from built-in defaults,
`config.d/` fragments, `config.json`, and environment variables. Environment
variables use the `MEMTOMEM_` prefix with nested sections separated by `__`
(double underscore). A whole section can also be given as one JSON object —
`MEMTOMEM_EMBEDDING='{"onnx_batch_size": 7}'` sets the same field as
`MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE=7` — and both shapes rank the same way
against the file layers. memtomem settings are never read from unprefixed
names. The unprefixed variables it does honour belong to other tools: the
Langfuse SDK credentials described in [Session Trace](#session-trace),
fastembed's `FASTEMBED_CACHE_PATH` and Hugging Face's `HF_HUB_OFFLINE` for
local models, and `CLAUDE_CONFIG_DIR`, `KIMI_CODE_HOME` and `KIMI_SHARE_DIR`
to find those clients' configuration.

The MCP server (`memtomem-server` or `mm serve`) also reads a `.env` file at
startup; other `mm` commands, including `mm web`, do not. It
searches upward from the directory memtomem is installed in, not from the
working directory, so for an install under your home directory the file it
finds is usually `~/.env`. Only the file's `MEMTOMEM_*` keys are applied (the
prefix is matched case-insensitively), and a variable already set in the
environment wins over the file when both use the same spelling. Write the
keys in upper case: on macOS and Linux a lower-case `.env` key is a separate
variable, and it can override an exported upper-case one. Every other key is left out and its name
logged once at INFO, so the unprefixed variables above have no effect in
`.env`: set them in the real environment or in your MCP client's `env` block
([MCP client setup](mcp-clients.md#11-environment-variable-overrides)).
`PYTHON_DOTENV_DISABLED=1` turns the file off; the Hermes plugin's bundled
server entry sets it, so under Hermes a `.env` does not configure that server.
The same entry sets `HF_HUB_DISABLE_IMPLICIT_TOKEN=1`, and the `onnx` extra it installs requires
`huggingface-hub` 1.20 or later, so under Hermes model downloads use neither a saved Hugging
Face login nor `HF_TOKEN`.

```bash
# Example: switch from Ollama to OpenAI
export MEMTOMEM_EMBEDDING__PROVIDER=openai
export MEMTOMEM_EMBEDDING__MODEL=text-embedding-3-small
export MEMTOMEM_EMBEDDING__DIMENSION=1536
export MEMTOMEM_EMBEDDING__API_KEY=sk-...
```

For interactive setup, run `mm init` instead of editing env vars by hand.

**On this page**

- [Precedence and merge behaviour](#precedence-and-merge-behaviour)
- [What leaves your machine](#what-leaves-your-machine)
- [Storage](#storage)
- [Embedding](#embedding)
- [Reset Flow](#reset-flow)
- [Search](#search)
- [Query Expansion](#query-expansion)
- [Context Window](#context-window)
- [Indexing](#indexing)
- [Rerank (Cross-Encoder)](#rerank-cross-encoder)
- [Access Frequency Boost](#access-frequency-boost)
- [Importance Boost](#importance-boost)
- [Entity Match Boost](#entity-match-boost)
- [Decay](#decay)
- [MMR (Maximal Marginal Relevance)](#mmr-maximal-marginal-relevance)
- [Namespace](#namespace)
- [Policy](#policy)
- [Webhook](#webhook)
- [Consolidation Schedule](#consolidation-schedule)
- [Health Watchdog](#health-watchdog)
- [Scheduler](#scheduler)
- [LLM](#llm)
- [Session Summary](#session-summary)
- [Session Trace](#session-trace)
- [Tool Mode](#tool-mode)
- [Web UI Mode](#web-ui-mode)
- [Context Gateway](#context-gateway)
- [Hooks](#hooks)
- [Advanced / operator environment variables](#advanced--operator-environment-variables)
- [Querying and Modifying at Runtime](#querying-and-modifying-at-runtime)

## Precedence and merge behaviour

memtomem resolves each field from up to four sources at startup, in order
of increasing priority:

1. **Built-in defaults** — the values in `config.py`.
2. **`~/.memtomem/config.d/*.json`** — drop-in fragments, applied in
   lexicographic filename order. Intended for administrators and external
   integration installers that need reversible layered settings. `mm init`
   does not create client fragments; it writes `config.json`. For `list[*]`
   fields, each fragment respects a per-field merge strategy (see below).
3. **`~/.memtomem/config.json`** — the user-managed override layer that
   `mm init` writes to. Every key here replaces whatever earlier layers
   produced for that field (REPLACE semantics across the board).
4. **`MEMTOMEM_*` environment variables** — highest priority. If an
   env var supplies a field, the corresponding entries in `config.d/` and
   `config.json` are skipped for that field — the rest of the section still
   comes from the file layers. Both binding shapes count: a
   `MEMTOMEM_<SECTION>__<FIELD>` variable, and a `MEMTOMEM_<SECTION>`
   variable whose JSON object contains the field. If you set both,
   the `__` variable normally takes precedence for that field, while the JSON object still
   supplies the other fields it names. The `__` value is merged into the JSON
   object under the field's lower-case name — replacing that key where the
   object already uses it, appended after the object's keys where it does not
   — and the object's keys are then matched case-insensitively, last one
   standing. So an object that spells one field twice wins only when its
   *other* spelling comes after the lower-case one. Clearing whichever
   variable is in force hands the field to the other rather than to the file;
   `mm config set` names both when both bind. Name matching is case-insensitive, so
   `memtomem_search__default_top_k` binds as well as the uppercase spelling.

### List field merge strategies

`list[*]` fields declare either `APPEND` or `REPLACE` in the type
annotation, and that strategy governs how `config.d/` fragments layer on
top of the default:

| Field | Strategy | Notes |
|-------|----------|-------|
| `indexing.memory_dirs` | APPEND | Each fragment contributes more roots, dedup by path string |
| `indexing.project_memory_dirs` | APPEND | Same, for project-scoped roots |
| `indexing.read_only_memory_dirs` | APPEND | Same, for roots that are indexed but never rewritten; must stay disjoint from the writable roots |
| `indexing.retain_missing_dirs` | APPEND | Same, for directories whose missing files stay searchable as an archive |
| `indexing.exclude_patterns` | APPEND | Multiple denylists merge cleanly |
| `search.system_namespace_prefixes` | APPEND | Integrations can add further hidden namespaces on top of the `archive:` / `agent-runtime:` defaults |
| `namespace.rules` | APPEND | Fragments can add path-to-namespace rules |
| `webhook.events` | APPEND | Fragments can subscribe to additional event types |
| `search.rrf_weights` | REPLACE | Positional tuning knob — appending would misalign `[BM25, Dense]` slots |
| `importance.weights` | REPLACE | Same positional constraint |
| `entity_boost.query_entity_types` | REPLACE | A fragment's list is the whole set of entity types to boost, not an addition |

`config.json` always replaces, regardless of strategy — it's the
explicit-user-override layer. Use a fragment in `config.d/` if you want
APPEND semantics.

### External edits while the Web UI is running

The Web UI server re-reads `config.json` and `config.d/*.json` on every
`GET /api/config` and at the top of every config-writing endpoint
(`PATCH /api/config`, `POST /api/config/save`, `POST /api/memory-dirs/add`,
`POST /api/memory-dirs/remove`). The two `memory-dirs` endpoints refuse
before that while an
[environment variable sets the list](#memory-directories-set-by-an-environment-variable).
This means:

- `mm config set ...` or a manual editor save while the server is running
  becomes visible on the next UI interaction (or when the tab regains
  focus), without a restart.
- The `search`, `decay`, `mmr` and `rerank` values read this way apply to the next search, with two
  exceptions. A new `search.tokenizer` applies once the keyword index is rebuilt for it. A new
  reranker applies once it is loaded:
  - A reranker that sends text to a remote provider is turned off before its replacement is built.
    Searches run without reranking until the replacement is loaded, and stay without it when the
    load fails or is interrupted; the server logs a failed load.
  - A local reranker stays in use until its replacement is loaded, and after a failed load.
  - A load that failed or was interrupted is not tried again when you edit other settings. Change
    the `rerank` settings, turn reranking off and on again, or restart `mm web`. After a restart a
    local model is loaded by the first search that uses it, not at startup.
  - While the configured reranker is not the one in use, the Reranker card in Settings says so.
    `GET /api/config` reports it as `config_rerank_live`: whether the reranker in use matches the
    config, whether one is in use, and its provider and model. An open page shows the state of its
    last request, so reopen Settings to see whether a load has ended.
  - The list of remote inference endpoints on Home includes a remote reranker that is still in use,
    also when the config no longer asks for it.
  - A search that has already taken its reranker at that moment still uses it, so it can still
    send its text to the previous provider.
  - When the reload fails before it reaches the reranker, for example in the file watcher update,
    the previous reranker stays in use until a later reload succeeds.
- The server keeps the embedding model and the LLM client it started with, and also the `access`,
  `importance`, `entity_boost`, `query_expansion`, `context_window` and `session_summary` values.
  Restart `mm web` after you change any of these. When you move `embedding` or `llm` to another
  endpoint, restart before you search: until then queries can still go to the old one.
- A subsequent UI save merges against the *current* disk state rather
  than overwriting the external change with a stale in-memory copy.
- If `config.json` is truncated or otherwise invalid when the server
  tries to reload it, the Web UI keeps the last-known-good in-memory
  config, surfaces a red banner on the Config tab, and refuses to save
  (HTTP 409) until the file is fixed. Run `mm init --fresh` or edit
  the file by hand to recover. If the file could not be read, restore its
  permissions; the next config read or save loads it. The banner names the
  file without its directory, and the server log has the full path.
- A section that parses but fails its cross-field validation, such as a
  stale `"dimension": 1024` left under an E5 model, is handled per layer when
  the Web UI re-reads:
  - **`config.json`**: the re-read fails like a truncated file. The running
    config stays, `GET /api/config` returns the section and the reason as
    `config_reload_error` (the red banner), and saves are refused (HTTP 409)
    until it is fixed.
  - **`config.d` fragment**: the section is skipped. When the re-read
    otherwise succeeds, the reload goes through on the values the section
    would have replaced, `GET /api/config` lists the section and the reason
    in `config_load_warnings`, and the rejection by itself leaves
    `config_reload_error` empty and saves not refused. A fragment edit also
    re-reads `config.json`, so one that is still invalid has the outcome of
    the `config.json` item. So does a rejected section that
    [`read_only_memory_dirs`](#read_only_memory_dirs--index-it-never-write-it)
    describes, which is fatal in a fragment too.
- Other loads (MCP startup, `mm status`, `mem_status` and `mm config show` on
  stderr) keep running on the values the section would have replaced and
  report the rejected section and its reason; `mem_status` lists it as a
  `config_section_rejected` warning. An out-of-range value or an unknown
  field is still skipped quietly in the Web UI and in those other loads.
- Those other loads also ignore a file they cannot use at all: unreadable, not valid JSON
  (an empty file and a UTF-8 byte order mark count), or not a JSON object. They name the file and
  the reason; `mem_status` lists it as a `config_file_unusable` warning. `mm status` stops before it
  reads `config.d` when there is no `config.json`, so use `mm config show` there. A section whose value is
  not an object, such as `"embedding": "onnx"`, is ignored and reported as a rejected section. The
  Web UI re-read ignores such a section in `config.json` too and, when the re-read otherwise
  succeeds, lists it in `config_load_warnings`. It does not succeed when the settings left without
  the section need a restart, for example a different chunk budget; the running config then stays.

Change detection is a cheap `os.stat` on `config.json` plus every
fragment in `config.d/`, so GET latency is effectively unchanged. No
filesystem watchdog is involved.

### Memory directories set by an environment variable

While `MEMTOMEM_INDEXING__MEMORY_DIRS`, or a `MEMTOMEM_INDEXING` JSON value with a
`memory_dirs` key, sets the memory directories, the Web UI does not add or remove one.
`POST /api/memory-dirs/add` and `POST /api/memory-dirs/remove` answer HTTP 409 and name the
variable, also when the directory to add is already in the list. The list saved in
`config.json` stays as it is, no directory is created and no chunks are deleted. Change the
list in the variable, or unset the variable to use the saved list again, and restart `mm web`.
In a `MEMTOMEM_INDEXING` value, remove only the `memory_dirs` key to keep its other settings.
When both variables carry the list, clear both, and clear every upper- or lower-case spelling
of a name. To index a directory the variable lists, use
its **Index** or **Reindex** button, or `mm index <dir>`.

### Delta-only save semantics

A save handles the fields you changed. It adds to `config.json` only values
that differ from the merged lower layers (defaults + env vars + `config.d/`
fragments), and removes an entry whose new value matches them. Entries of
other fields keep their value, also when you changed one at runtime without
persisting it; only a path under `$HOME` is rewritten as `~/...`. When you save through any path — `mm config set`,
`PATCH /api/config`, the Web UI's section "Save" buttons, or `memory-dirs/add|remove` — memtomem
computes the difference against a freshly built comparand and writes
only the delta. Three kinds of silent leftovers this prevents:

- **Default leftovers.** Toggling "MMR enabled" on and back off in
  the Web UI no longer pins `mmr.enabled=false` into `config.json`
  (where it would shadow a `config.d/` fragment that set it True).
- **Environment leftovers.** Running once with `MEMTOMEM_MMR__ENABLED=true`
  and saving does not bake the env value into `config.json`; the
  moment the env var is unset, the field reverts correctly. A value that
  `config.json` already holds for that field stays there when you save
  another field. Once the variable is unset it applies again, if it is valid
  with the rest of its section.
- **Fragment leftovers.** Saving an unrelated field does not copy
  `config.d/` fragment values into `config.json`. Fragment edits stay
  the source of truth and take effect on the next load.

An entry that no longer changes anything therefore stays until you save that
field or run `mm config unset`. Until then it hides a `config.d/` fragment that
you add for the same field later. `indexing.memory_dirs` is an exception: any
save removes a list that equals the lower layers, unless an environment variable
sets it or the `indexing` or `embedding` section of `config.json` is
[ignored](#a-section-that-failed-validation).

A save is refused when a restart would not accept a section you changed. This
happens when your change does not fit another value that a restart uses. For
example, with `rerank.min_pool` 100 saved and 10 set at runtime, persisting
`rerank.max_pool` 50 is refused. `embedding` and `indexing` are checked together.
This check does not refuse the save for a fault in a section you did not change,
and the fault stays in the file. The checks that ran before it still apply: `mm
config set` refuses an edit of another setting while the chunk sizes do not fit
the embedding profile. `mm config show` lists the values that are set now, also when a restart
would not accept them. What helps depends on where the other value comes from:

- You changed it at runtime only: save both in one change, or the other one
  first.
- An environment variable sets it: change or unset the variable.
- It is wrong in the file, also when another process wrote it there: correct it
  in the file.

`POST /api/config/save` saves the running configuration without naming fields.
It writes every value that differs from the lower layers, runtime changes
included, and removes the entries that match them, with three exceptions. It
leaves a section of `config.json` that
[failed validation](#a-section-that-failed-validation) as it is. It does
not remove an entry that an environment variable hides. It also does not remove
the entries of a section that a `config.d/` fragment sets while that section, or
the whole fragment, is ignored because it is not valid; `indexing` counts as
such a section while a fragment's `embedding` is ignored. This last exception
covers an entry only while the running value equals the one the file gives when
the save reads it: not after you changed the value at runtime, and not after
another process changed the entry. It does not cover `indexing.memory_dirs`, or
a fragment of which only one field is skipped
([#4437](https://github.com/memtomem/memtomem/issues/4437)).

An entry that stays can conflict with a fragment that you fix later, and the
section of `config.json` then [fails validation](#a-section-that-failed-validation).
Remove the entry with `mm config unset`.

Two consequences are visible from `mm config set`, which reports them
rather than leaving you to discover the divergence later (issue #2108):

- **The env var still wins.** With `MEMTOMEM_SEARCH__DEFAULT_TOP_K`
  exported, `mm config set search.default_top_k 44` writes `44` to
  `config.json` and warns that the variable "is set and takes
  precedence", naming the effective value that remains in force. The
  write is not wasted — it applies the moment the variable is unset.
  A whole-section variable gets its own wording, because the remedy is
  wider than the key being reported: it "carries" the field in its JSON
  payload, and unsetting it releases every other field that payload names.
- **Setting the value the comparand already supplies removes the pin.**
  If `config.json` pinned `33` and you set the value an env var, a
  fragment, or the default already provides, the delta is empty, so the
  entry is pruned; the command says `config.json no longer pins
  search.default_top_k`, shows what it held, and names the env var when
  one is responsible. Use `mm config unset` when removal is the goal.

The MCP tool `mem_config(persist=true)` reports `(persisted to config.json)`
only if the key is in the file. Otherwise it explains why the key was removed.
In either case, it identifies any environment variable that overrides the key.
Even with `persist`, that variable determines the value on restart.

Like `mm config set`, the tool compares the file contents before and after
the write while holding the lock. This keeps concurrent writes out of the
comparison. The *effective* value that `mm config set` reports comes from
a separate read after the lock is released, so it can reflect a later change.

Relatedly, `mm config set`, `mem_config` and `PATCH /api/config` re-check the
whole section's cross-field invariants, on the values in effect, before
writing. A combination the section validator rejects (say
`indexing.max_chunk_tokens` below `min_chunk_tokens`) is refused rather than persisted and then silently
dropped by every subsequent load. Each surface reports it in its own
idiom: `mm config set` exits 1 with `<key> was not saved.`, the MCP
`mem_config` tool returns `Cannot set '<key>': ...` and neither persists
nor applies the change, and `PATCH /api/config` lists the section in
`rejected` with the live config left untouched. The CLI message speaks
only for the requested value: reading a legacy config on the way in can
still run the `auto_discover` migration, which writes.

The check does not cover a value in `config.json` that an environment variable
hides. With `MEMTOMEM_RERANK__MIN_POOL=20` set and `rerank.min_pool` saved as
`100`, `mm config set rerank.max_pool 50` is accepted. Once the variable is
unset the two saved values conflict and the section
[fails validation](#a-section-that-failed-validation). `mm config unset`
removes a saved value, also when the conflict stops memtomem from loading its
configuration. If the value that then applies conflicts with the other key too,
unset both.

A web PATCH is validated as a whole rather than key by key, because the
Settings card sends every field you edited in one request: lowering
`indexing.max_chunk_tokens` and `target_chunk_tokens` together is
accepted even though either one alone would break the invariant.

### Saving over a broken file

A save merges into the existing `config.json`, so it refuses when it cannot keep what the file
holds, and leaves the file as it is:

- the file cannot be read or is not valid JSON;
- its top level is not an object;
- the value of a known section is not an object, such as `"embedding": "onnx"` or `"search": null`.

`mm config set` exits 1, the MCP `mem_config` tool rolls the runtime value back, and the Web UI
answers HTTP 409. Each names the reason. Fix the file, or move it away to continue without it, on
the defaults, environment variables and `config.d`. Then restart a running MCP server: it keeps the
configuration it loaded. A server that loaded its configuration while the file was broken refuses to
save until it has loaded it again. The Web UI does that by itself after an edit, but not after a
change of permissions alone; restart `mm web` then. A missing file and an unknown top-level key do
not refuse.

A save also refuses, and leaves the file as it is, when the result would hold infinity or NaN, which
JSON cannot represent. A number too large for a float, such as `1e400`, counts: it is infinity once
it is read. This includes a file that already holds `Infinity` or `NaN`; it still loads. The message
names up to three settings. If there is one, give it a valid value with `mm config set <key> <value>`.
If there are several, remove them in one `mm config unset <key> <key>`, because a save that leaves one
behind is refused as well. Edit the file for a key that these commands do not accept. A key that is not
a memtomem setting is not named, only the section it is in; look in the file for `Infinity`, `NaN` or a
very large number.

#### A section that failed validation

A section can be an object and still be ignored, because its values do not fit together, such as
`indexing.min_chunk_tokens` above `max_chunk_tokens`. Saving a setting in another section works, and
leaves the ignored section exactly as it is in the file. The same goes for the `auto_discover`
migration when the section is `indexing`.

Repair the section in an editor or with `mm config set`, which changes only the field you name and
keeps the rest. It exits 1 and leaves the file as it is when the section would still be invalid. If
two fields are wrong, correct them in an editor, or remove one first with `mm config unset`.

The Web UI and the MCP `mem_config` tool do not save a change to an ignored section: they run on
other values for it. The Web UI answers HTTP 409, also when you remove a memory directory or add a
new one while `indexing` is ignored; `mem_config` rolls the runtime value back. After the repair, the Web UI
loads the file by itself, but only when no section of `config.json` fails validation any more. Until
then it answers every save with 409, as after
[any other edit](#external-edits-while-the-web-ui-is-running). Restart `mm web` when it reports that
the new settings need a restart, such as another chunk budget, or when it still shows the section as
ignored: an edit made during a save is not noticed. Restart a running MCP server in any case.

While `embedding` is ignored, a save writes only the `indexing` fields you change, because the
`indexing` defaults depend on the embedding model.

### Moving `config.json` between machines

Path-typed fields (`storage.sqlite_path`, `session_trace.jsonl_path`,
`indexing.memory_dirs`, `indexing.project_memory_dirs`) under `$HOME`
serialize as `~/...` on write, so a config copied to a machine with a
different `$HOME` resolves correctly via
`Path.expanduser()` on read. Paths *outside* `$HOME` (`/var/...`,
`/opt/...`) stay absolute because their meaning is genuinely
machine-specific.

`indexing.memory_dirs` participates in delta-only save, so on the
machine where it was set the file typically omits it. When copying an
existing `config.json` to a new machine, any `indexing.memory_dirs`
entry that points at provider-specific paths (e.g.
`~/.claude/projects/<project-A>/memory/`) carries over as-is — the
project-A path won't exist on the destination and won't be replaced
by detection on the target. Reset it explicitly when migrating:

```bash
# Option 1: targeted removal of the carried-over entry
mm config unset indexing.memory_dirs

# Option 2: re-run the wizard with --fresh
mm init --fresh

# Option 3: remove the indexing section by hand
#          (edit ~/.memtomem/config.json)
```

> **Backward compatibility.** Configs written before home-relative
> serialization landed (≤ 0.1.36) carry absolute paths. Loading them
> on the same machine still works. The next save through any writer
> (`mm config set`, the Web UI, `mm init`) rewrites home-rooted paths
> into `~/...` form automatically. A setting saved with `mm config set`, the
> Web UI or `mem_config` leaves the paths in a section that
> [failed validation](#a-section-that-failed-validation) as they are.

> **Syncing memories across personal devices?** See
> [Multi-device sync](multi-device-sync.md) for the recommended
> namespace-aligned layout, a `.gitignore` recipe that keeps `*.db`
> out of the synced tree, and `mm sync-doctor` for catching the
> common footguns.

### Removing individual overrides (`mm config unset`)

`mm config unset <key>` drops a single pinned entry from
`~/.memtomem/config.json`. Each key is `section.field` form and the
command is idempotent — running it on a key that isn't pinned exits 0
so scripts can re-run safely. Unknown keys exit 1 with a typo
suggestion when one is nearby. When every override is removed the
config file itself is deleted.

If the file does not pin the key, the command loads the configuration
the same way the server does. It reports `(already at default)` only
if the effective value matches the default. Otherwise it shows the
effective value, masking it for
credentials. A `MEMTOMEM_*` variable is named when one owns the
field, because that is resolvable exactly and it outranks the file
either way. No other layer is named — a non-default value does not
prove a `config.d` fragment wrote it, since the embedding profile
derives some fields and a deprecated key in `config.json` migrates
into its replacement. The reading is taken after the write, so a config
the loaders cannot build costs the detail and nothing else.

```bash
mm config unset mmr.enabled                    # drop one key
mm config unset mmr.enabled search.default_top_k  # best-effort multi-key
```

Because `config.json` is delta-only (see above), the underlying
`config.d/` fragment or built-in default immediately takes effect on
the next load. For a wholesale reset of wizard-untouched keys, prefer
`mm init --fresh`.

### Resetting wizard-untouched leftovers (`--fresh`)

`mm init --fresh` removes from `config.json` every wizard-untouched
canonical key whose value differs from the built-in default, before
it saves the wizard's choices. It does not remove credentials
(`api_key`, `secret`, the Langfuse keys), endpoints (`base_url`,
`webhook.url`, `session_trace.langfuse_host`), protection settings
(`indexing.read_only_memory_dirs`, `indexing.index_masking_manifest_path`),
several user-curated lists (`indexing.exclude_patterns`, `indexing.project_memory_dirs`,
`indexing.retain_missing_dirs`, `namespace.rules`, etc.), or user-added
keys outside the canonical `Mem2MemConfig` shape. A timestamped backup
(`config.json.bak-<unix-ts>`) is written before any drop so the
previous state is recoverable.

The English and Korean-optimized presets, and `--provider onnx` alone, do not
replace an ONNX model that `config.json` or `config.d/` already sets.
`mm init` then leaves the `embedding` settings as they are, also with
`--fresh`, and says which model it kept. To change the model, name it with
`--provider onnx --model <name>` or pick it in the Advanced wizard.

Changing the embedding model can leave settings that only fit the previous
one, such as `embedding.onnx_variant` or `indexing.hard_max_chunk_tokens`.
If the server could not use the result, `mm init` lists the settings that
depend on the model and exits 1 with `config.json` unchanged. Correct or
remove the ones that do not fit, where they are set. When an environment
variable sets the embedding provider, model or dimension, the embedding settings
are not checked, but an `indexing` section that the server would ignore is still
refused.

A memory directory that overlaps an `indexing.read_only_memory_dirs` entry is
refused in the same way, also when an environment variable currently replaces
one of the lists: `mm init` checks the configuration a second time as it would
load without `indexing.memory_dirs`, `indexing.project_memory_dirs` and
`indexing.read_only_memory_dirs` in the environment, and names the variables it
set aside when that check is the one that fails. It can miss an overlap that
appears only after some of several such variables are unset. A `MEMTOMEM_INDEXING`
value is checked with those three lists removed and its other fields kept, so
when one of the other fields decides whether a `config.d` file is used, the
result can differ from unsetting the whole variable, in either direction.

If the web UI is running, restart it after `--fresh` so its
in-memory cache doesn't re-pin the dropped values on the next save.

## What leaves your machine

The memtomem server runs on your machine, and its database and Markdown files
stay there. With the defaults (BM25-only search, no LLM, no reranker) the
server sends none of your note text anywhere. The local ONNX and fastembed
models download their weights once and then run in-process.

Some optional providers send text to an outside service. Each one is off until
you configure it:

| Setting | Text sent | When |
|---------|-----------|------|
| `embedding.provider=openai` | Each chunk's text with its heading path, when it is indexed; search queries that use dense retrieval; the text checked by `mem_conflict_check`; a pending candidate's text when `mem_candidate_evidence` gathers evidence; LangGraph store queries and record text | Indexing (`mem_add`, `mm index`, the file watcher, Web UI uploads, imports), dense searches, and those tool calls. Sent to `api.openai.com`, or to `embedding.base_url` when set |
| `embedding.provider=ollama` with a non-local `base_url` | The same text as the OpenAI row | The same events as the OpenAI row. Sent to `embedding.base_url` |
| `llm.enabled=true` with `openai`, `anthropic`, or a non-local `base_url` | The original search query (`strategy="llm"` expansion or `mm search --translate en`); chunk text (`mem_auto_tag`, `mem_entity_scan`, consolidation including scheduled policy runs, source summaries, chunk context); chunks written during a session (session summaries). If memtomem cannot identify all of a session’s writes, it summarizes chunks from the same namespace and time window. These can include writes from other sessions. | Per feature, see [LLM Providers](llm-providers.md#what-llm-powers). Session summaries are on by default once an LLM is enabled |
| `rerank.enabled=true` with `rerank.provider=cohere` | The query and the full text of every candidate chunk in the rerank pool (sized as described in [Rerank](#rerank-cross-encoder)) | Every reranked search |
| `session_trace.langfuse_enabled=true` | Session command traces. In every `payload_mode`, the trace metadata includes the command line of `mm session wrap` and the summary text given to `mm session end`. The `redacted` and `full` modes also include inputs and outputs. `redacted` masks secret-looking fields, not ordinary prose | Each traced `mm session` command. With no host configured, the Langfuse SDK sends to its default, `https://cloud.langfuse.com` |
| Personal live search collections | The search text goes to the single selected app. Notion also receives a fixed search during connection verification. A filter limits Notion searches to the workspace. If a workspace-owned connection later gains AI search and the filter fails, a query may reach connected sources before memtomem blocks the connection. Overlapping searches can send more than one query ([details](reference/data-config-cli.md#live-search-collections)). Results return directly to the CLI or MCP caller. | Explicit [collection search or connection](reference/data-config-cli.md#live-search-collections) |
| `webhook` URLs | The query for search events, the question for ask events, the file path for add events | Each matching event |

Check each provider’s endpoint to see where it sends requests. An `openai`
provider can use a local vLLM or LM Studio server. An `ollama` provider can
send requests to another host. A `base_url` on `localhost`, `127.0.0.1`, or `::1` keeps the request
on your machine, unless your environment routes HTTP through a proxy
(memtomem's HTTP clients honor the standard proxy environment variables) or
the local server itself forwards requests to a hosted model. The `openai` LLM provider with no `base_url` set uses the LLM
default, `http://localhost:11434`. The `anthropic` provider replaces that exact
value with `https://api.anthropic.com`, even when you set it explicitly.

If a `base_url` contains a user name or password, percent-encode `@`, `/`, `?`, and `#`
in it. An unencoded `/` ends the host part early, so the request would go to another host.
A `base_url` with an unencoded `@` after the host part is therefore refused; write one that
belongs to the path as `%40`.

To see which endpoints your configuration sends text to, run `mm status` (or
call `mem_status`): its "Remote inference endpoints" block lists each configured
embedding, LLM, and reranker endpoint that is not on a loopback address. The
server also logs a warning the first time it connects to one, and `mm init`
lists them after writing the config. Home in `mm web` lists them too. `mm web` keeps the
embedder and the LLM client it started with until you restart it, so after you change or turn
off one of them in the config, Home still lists the remote endpoint in use. That list covers these inference
endpoints only, not Langfuse, webhooks, or what the MCP client does with the
results it receives.

MCP tools also return note text to the AI
client that called them, such as Claude Code, Codex, or Claude Desktop. That
client sends it to its own model provider as part of the conversation, under
that client's terms; memtomem does not control that step.

## Storage

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_STORAGE__BACKEND` | `sqlite` | Storage backend |
| `MEMTOMEM_STORAGE__SQLITE_PATH` | `~/.memtomem/memtomem.db` | SQLite database path |
| `MEMTOMEM_STORAGE__COLLECTION_NAME` | `memories` | Collection name |

## Embedding

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_EMBEDDING__PROVIDER` | `none` | `none` (BM25 only), `onnx` (local), `ollama` (local server), or `openai` (cloud; sends note text and queries to the configured endpoint, OpenAI by default, see [What leaves your machine](#what-leaves-your-machine)) |
| `MEMTOMEM_EMBEDDING__MODEL` | _(empty)_ | Embedding model name (depends on provider) |
| `MEMTOMEM_EMBEDDING__DIMENSION` | `0` | Vector dimension (must match the model; 0 = BM25 only) |
| `MEMTOMEM_EMBEDDING__BASE_URL` | _(empty)_ | API endpoint URL (Ollama defaults to `http://localhost:11434` when unset) |
| `MEMTOMEM_EMBEDDING__API_KEY` | _(empty)_ | API key (required for OpenAI) |
| `MEMTOMEM_EMBEDDING__BATCH_SIZE` | `64` | Texts per embedding API call |
| `MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE` | `8` (`4` for `multilingual-e5-small` when unset; `memtomem-embed-small` always uses 1) | Texts per local FastEmbed/ONNX inference batch (runtime-mutable) |
| `MEMTOMEM_EMBEDDING__MAX_SEQUENCE_TOKENS` | `1024` (`multilingual-e5-small` and `memtomem-embed-small` require `512`) | Actual-token cap per local ONNX input; `0` restores the model limit, except for those two models, which reject it (restart required) |
| `MEMTOMEM_EMBEDDING__ONNX_CPU_MEM_ARENA` | `false` | Cache CPU allocations for reuse; disabled by default to release peak RSS after local ONNX indexing (restart required) |
| `MEMTOMEM_EMBEDDING__MAX_CONCURRENT_BATCHES` | `4` | Max parallel embedding requests |
| `MEMTOMEM_EMBEDDING__THREADS` | `4` (`2` for `multilingual-e5-small` when unset) | ONNX intra-op thread cap for the local `fastembed` provider |
| `MEMTOMEM_EMBEDDING__PROGRESS_THRESHOLD` | `32` | Emit per-file `chunk_progress` updates when one file produces more than this many chunks (`0` = always emit) |

See [Embedding Providers](embeddings.md) for the supported model list and the dimension values you must use with each one.

The ONNX sequence cap changes only the text sent to dense inference: stored
chunk content and BM25 indexing remain complete. If an existing ONNX index was
created before this cap was enabled, force-reindex every memory directory so
old and new vectors use the same prefix policy. Set
`MEMTOMEM_EMBEDDING__MAX_SEQUENCE_TOKENS=0` before restart to retain the
model's previous maximum context instead. This paragraph describes models other
than `multilingual-e5-small` and `memtomem-embed-small`, which do not truncate
passages and reject `0` (see [CPU ONNX profiles](#cpu-onnx-profiles)).

The ONNX CPU memory arena changes allocator reuse only, so toggling it does not
change the embedding policy fingerprint and does not require re-indexing. It is
a restart-only setting because ORT session options are fixed at model load. The
default `false` releases peak allocations after indexing; set it to `true` only
for an explicit compatibility or throughput trade-off.

## Reset Flow

Changing the embedding provider, model, dimension, or ONNX sequence-token
policy *after* content is indexed produces an **embedding mismatch**. The DB
stores a policy fingerprint alongside its vectors; on mismatch memtomem blocks
index writes and disables dense retrieval while BM25 remains available. The
tool surface advertises the fix via a `fix` hint, and `mem_status` reports the
mismatch under `warnings[]` (see below). Pre-fingerprint ONNX databases are
treated as using the native model limit (`max_sequence_tokens=0`).

If a config file, or its `embedding` section, could not be used (`mm config show` warns about it),
fix that file first. The reset below refuses and deletes nothing when the configuration it would
apply was loaded without it, on the CLI (with `--yes` too), over MCP and in the Web UI, because
those settings may not be the ones you wrote. A server still running on a valid configuration it
loaded before the file broke applies that one. Restart the MCP server and `mm web` after fixing
the file. A file in `config.d` that cannot be used refuses even if it was not about embeddings,
because its content is unknown; fix or remove it. A missing `config.json` does not refuse.
`mm embedding-reset --mode status` keeps working and names the file and the reason. While a file is
left out, the indexing errors, `mem_status`, `mem_watchdog` and the Web UI banner name it instead
of a reset. If fixing it restores the stored
settings, restart any running server and do not reset: the vectors are valid.

Saving a setting refuses too while `config.json` cannot be used, or while one of its sections is not
an object, and leaves the file as it is. See [Saving over a broken file](#saving-over-a-broken-file).

A process that was already running when another process changed the store's embedding settings
finds out in one of two ways. A search that is checked against the store says so in its own
notice. A refused vector write is recorded: from then on the process's status, indexing and
banner messages say the stored settings changed while it was running. A reset from that process
is refused and changes nothing, because it would apply the settings it is running with and delete
the vectors built since. Run `uv run mm embedding-reset` in a shell to see the stored settings next
to the configuration, make them agree, and restart that process.

To resolve it, pick **one** of:

- **Re-index from scratch (destructive, recommended when you really are
  switching models):**

  ```bash
  uv run mm embedding-reset --mode apply-current   # drops old vectors
  uv run mm index --force <memory_dir>             # re-embed (repeat per memory_dir)
  ```

  MCP equivalent: `mem_embedding_reset(mode="apply_current")` followed by
  `mem_index(path="...", force=true)`.

  `--force` re-embeds; it does not re-resolve namespaces, so every file keeps
  the namespace its chunks are stored under. The one thing that still
  overrides that is a namespace the caller *names* — `--namespace` on the CLI,
  `mem_index(namespace="...")` over MCP — which is intent, and moves the rows
  it reaches.

  > **A namespace you did not type does not move anything.** An agent session
  > (`mem_session_start(agent_id=...)`) or a current namespace set with
  > `mem_ns_set` binds *new* files only: a source the index has never seen is
  > stamped with it, and an already-indexed file keeps what it has. So the
  > recovery is safe to run from either surface.

  To apply
  changed [namespace rules](#namespace-rules-path-based-auto-tagging) to
  already-indexed files, run
  `mm index --reassign-namespaces <memory_dir>` — it overwrites stored
  namespaces (agent session namespaces included) and implies `--force`. A
  plain `--force` run reports how many files kept a namespace the current
  rules would assign differently.

- **Restore the stored embedding settings (useful if config drift was accidental):**

  ```bash
  uv run mm embedding-reset --mode revert-to-stored
  ```

  This CLI mode **only reports stored settings and recovery instructions**.
  It does not repair the mismatch, save embedding settings, or contact a
  running server. Choose one of the methods it describes:

  - For a persistent correction, set `embedding.provider`, `embedding.model`,
    and `embedding.dimension` in `~/.memtomem/config.json` to the reported
    values, along with `embedding.max_sequence_tokens` when reported. Check
    overriding `MEMTOMEM_*` environment variables and embedding policy settings:
    matching the identity alone may not resolve a policy mismatch. Restart
    affected servers and run `mm embedding-reset --mode status` to verify.
  - For a runtime correction, call
    `mem_embedding_reset(mode="revert_to_stored")` on the running MCP server.
    That server swaps its embedder to match the DB. This affects only the
    server handling the call and does not persist settings to `config.json`.
    It rebuilds the embedding section the way startup does, so values you
    set yourself are kept and values the previous model generated (threads,
    ONNX batch size, the chunk token budget) are derived again for the
    stored model. It refuses before changing anything when a setting you
    keep does not fit the stored model, such as a quantized `onnx_variant`
    under MiniLM or an explicit `chunk_model_tokens` above E5's 512.

  CLI `status` and `revert-to-stored` do not migrate or write `config.json`.
  They still initialize storage and may create or initialize the database;
  they are not fully read-only database queries.

  Revert requires a complete stored identity. If a real provider's model or
  the provider itself is missing or empty, status reports that field as
  `unknown` and revert refuses without changing the runtime. The JSON status
  retains the existing string fields, using `""` for unknown values and
  `model_mismatch: true`. A stored `none` provider with no model is valid.

  Revert keeps `embedding.onnx_variant` and `embedding.onnx_artifact_path`
  from the running config. When the database holds vectors, revert refuses
  without changing the runtime unless the stored policy records that same
  variant and artifact. A policy with no variant recorded counts as `fp32`.
  For `embeddinggemma-2` the whole recorded policy must match: model revision,
  tokenizer, prompts and token cap. The same holds for `memtomem-embed-small`,
  whose policy names the checksums of its files. To
  proceed, set `onnx_variant` (and its artifact path) to what the store was
  built with, or reset with `apply_current` and re-index. An empty database
  instead records the policy the revert runs. Revert also refuses when another
  process has changed the recorded embedding since this server started;
  restart the server so it reads the current one.

  Partial identities are never filled from configuration, even when the
  recorded half matches it or the database is empty. Restore the identity
  from a known-good backup, or explicitly use `apply-current`, then run
  `mm index --force <memory_dir>`. New/legacy databases with neither identity row still
  initialize from configuration; valid empty `none` stores still adopt the
  configured provider when ordinary components are built.

> **Stop other `mm` processes first.** Run `embedding-reset` against an
> idle DB — shut down `mm web`, the MCP server, and any background `mm
> index` runs before invoking the CLI. The MCP runtime correction above is
> called on the server that remains running. A process left running keeps the
> old model until you restart it. It cannot write old-model vectors into the
> reset store, because those writes are refused, but it still gets in the way:
>
> - It cannot index new content, and its searches use keywords only, with a
>   notice. A query it answered shortly before can still come from its cache.
> - If it is embedding a file, it holds that file's lock. `mm index --force`
>   gives up on the file after 10 seconds, indexes the others and exits with
>   status 1. Run it again once the process has stopped.
> - A reset started from it is refused, because it would switch the store back
>   to the old model and delete the new vectors.

`mem_status` emits a `warnings[]` array entry with this schema when a
mismatch is detected:

```
{"kind": "embedding_dim_mismatch",
 "stored":  {"provider": "...", "model": "...", "dimension": N,
             "policy_fingerprint": "...", "max_sequence_tokens": 0},
 "configured": {"provider": "...", "model": "...", "dimension": M,
                "policy_fingerprint": "...", "max_sequence_tokens": 1024},
 "chunks": 42,
 "vectors": 21,
 "detail": "Reset drops 21 vector row(s); 42 chunk(s) stay but need `mm index --force <path>` to re-embed.",
 "fix": "uv run mm embedding-reset --mode apply-current",
 "doc": "docs/guides/configuration.md#reset-flow"}
```

Policy-only drift uses `kind: "embedding_policy_mismatch"`. The `kind` field
is an open enum — new warning kinds may be added in future releases without
changing the envelope shape.

While the mismatch stands, every affected search also says so in-band, on
each call rather than once per server process:

```
(dense retrieval did not contribute to this query — the stored embeddings do
not match the configured embedding policy: DB stored none (0d), config uses
onnx/bge-small-en-v1.5 (384d). Fix: run `mm embedding-reset` ...)
```

`mm search` prints it to stderr for every `--format`, so stdout payloads keep
their shape — `--format json` remains a bare list. The one stdout change is in
`--format table`, whose footer marks the leg that dropped out
(`1 BM25 + 0 dense (suppressed: embedding mismatch) → 1 results`).
`mem_search` and
`mem_agent_search` append it to the text formats and to the `hints` array of
`output_format="structured"`. A search that weighted dense to zero is not
reported — it got the retrieval it asked for.

## Search

Search fuses two retrievers: **BM25** (keyword/lexical matching, via SQLite FTS5)
and **dense** (semantic vector) search, combined with **RRF** (Reciprocal Rank
Fusion). The variables below tune each retriever and the fusion.

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_SEARCH__DEFAULT_TOP_K` | `10` | Default number of search results |
| `MEMTOMEM_SEARCH__BM25_CANDIDATES` | `50` | BM25 pre-filter candidate count |
| `MEMTOMEM_SEARCH__DENSE_CANDIDATES` | `50` | Dense vector pre-filter candidate count |
| `MEMTOMEM_SEARCH__RRF_K` | `60` | RRF fusion smoothing constant |
| `MEMTOMEM_SEARCH__ENABLE_BM25` | `true` | Enable keyword (FTS5) retriever |
| `MEMTOMEM_SEARCH__ENABLE_DENSE` | `true` | Enable semantic vector retriever |
| `MEMTOMEM_SEARCH__RRF_WEIGHTS` | `[1.0, 1.0]` | RRF weights for `[BM25, Dense]` — adjust to favor one retriever |
| `MEMTOMEM_SEARCH__TOKENIZER` | `unicode61` | FTS tokenizer (`unicode61` or `kiwipiepy`) |
| `MEMTOMEM_SEARCH__CACHE_TTL` | `30.0` | Search result cache TTL in seconds |
| `MEMTOMEM_SEARCH__SYSTEM_NAMESPACE_PREFIXES` | `["archive:", "agent-runtime:"]` | Namespace prefixes excluded from default search (max 10; no NUL character) |

Chunks in system namespaces (e.g. `archive:*` and the per-agent `agent-runtime:*` buckets) are hidden from `namespace=None` searches but remain retrievable with an explicit namespace argument. `namespace="!system"` applies the same exclusion explicitly, so it also overrides an active session or agent namespace on `mem_search` and `mem_recall`. Set to `[]` to make all namespaces searchable by default.

SQLite stops reading a `LIKE` pattern at the first NUL character, so memtomem rejects prefixes that contain one. If `config.json` or a `config.d` fragment supplies such a prefix, a tolerant load ignores that file’s entire `[search]` section and uses the values from lower layers. A strict load fails.

If you set `MEMTOMEM_SEARCH__SYSTEM_NAMESPACE_PREFIXES`, memtomem skips the prefix lists in the files. A NUL in the variable makes the load fail. See [External edits while the Web UI is running](#external-edits-while-the-web-ui-is-running) for how each interface reports the rejected section.

### Prefix index of the keyword table

Each plain word of a query is matched as a prefix, so `deploy` also finds `deployment`. A newly
created store keeps a prefix index for prefixes of one to three characters in its keyword table,
which makes long queries on a large store faster and returns the same rows and scores. The
keyword index was about 2.8 times larger with it on a 72,000-chunk store.

A store created earlier keeps the table it has, and searches exactly as before, until its keyword
index is rebuilt. SQLite cannot add the option to an existing table, so a rebuild creates the
table again and fills it from the stored chunks.

Status (`mem_status` or `mm status`) reports `keyword_index_no_prefix_index` for such a store
once it holds 10,000 chunks or more, counting every chunk in the store. A smaller store gains
less from the rebuild and is not told. The notice is not shown while the same report has a
`tokenizer_fallback`, `tokenizer_switch_pending`, `keyword_index_tokenizer_mismatch` or
`keyword_index_tokenizer_unknown` warning.

To add it, [rebuild the keyword index](#rebuild-the-keyword-index).

### Rebuild the keyword index

Every process writes keyword rows with its own `search.tokenizer`. When two processes use one
store with different tokenizers, each can miss the notes the other one indexed. Two minor versions
of `kiwipiepy`, such as 0.25 and 0.26, are different tokenizers too: each splits some Korean words
its own way. Two patch versions are treated as the same.

From 0.8.1, the store records which tokenizers have written to its keyword index
since it was last empty or rebuilt. Status reports `keyword_index_tokenizer_mismatch` when they are
not exactly the one the reporting process uses. Beside a `tokenizer_fallback` warning it is left
out, because that warning's remedy already ends in a rebuild. No warning does not prove that the
index is consistent:

- A store that already held notes when it was upgraded has no record until its index is rebuilt, or
  is emptied and written again. Status reports `keyword_index_tokenizer_unknown` for it if search
  uses a `kiwipiepy` whose version it can tell. With `unicode61` it says nothing.
- Rows that a `kiwipiepy` process wrote while it could not load kiwipiepy are recorded as
  `unicode61`.
- memtomem 0.8.0 and earlier do not update the record. After one of them writes to the store or
  rebuilds its index, the warning can be missing or wrong until a rebuild on a later release.
- `mm web` has no status report. What it writes shows up in the status of your MCP servers, but one
  that only searches with another tokenizer is not reported.

`mm init` rebuilds the index of the active database when that record names another tokenizer or
another minor version of `kiwipiepy`, even if the run changes no setting. Without a record it does
not. That replaces the index for every process, but it does not change
what the others tokenize with: the steps below cover them too. If `kiwipiepy` is set but cannot be
loaded where `mm init` runs, a run that changes neither the database nor the tokenizer leaves the
index as it is. A run that changes either still rebuilds, with `unicode61`, and says so.

A rebuild must run on a memtomem release later than 0.8.0: 0.8.0 gives the same reply but neither
adds the prefix index nor updates the record.

To rebuild:

1. Decide which tokenizer the store should use, `unicode61` or `kiwipiepy`. Status shows what the
   reporting process uses, which may have been set at runtime and never saved.
2. Let running indexing commands finish, then stop every process that opens the store: the MCP
   servers of all your agents, `mm web`, `mm shell`, and applications embedding memtomem. One left
   on another tokenizer keeps writing its own kind of rows, after the rebuild too. Before you start
   them again, make each one start with the tokenizer from step 1:
   - Set `search.tokenizer` by hand in the config file it reads. `mm config set` would already
     rebuild.
   - Correct or remove a `MEMTOMEM_SEARCH__TOKENIZER` variable, or a `tokenizer` in a
     `MEMTOMEM_SEARCH` JSON object, in its environment. Either overrides the file. An MCP server
     can also get them from a `.env` file, as described at the top of this page.
   - For `kiwipiepy`, give it the `korean` extra
     ([how to do that for each agent](korean-keyword-search.md#one-server-per-host)), and the same
     minor version of kiwipiepy everywhere, `mm web` and embedding applications included. A `uvx` server gets the newest version when its
     environment is built and then reuses that environment. While every client is closed,
     `uv cache clean kiwipiepy kiwipiepy-model` and `uv cache prune` make the next start build it
     again. A `uv tool` installation, which `uvx` can reuse, keeps its version until you run
     `uv tool upgrade memtomem`, which also moves its dependencies. If `Keyword search:` shows `kiwipiepy` without a version,
     that process cannot tell which one it runs: compare the installed packages instead.
3. Start those processes again and check `mem_status` on each MCP server. Each must show the same
   store, the tokenizer from step 1 as `search.tokenizer`, the same text after `Keyword search:`
   (a `kiwipiepy` without a version is compared by its installed package, as in step 2), and neither `tokenizer_fallback` nor `tokenizer_switch_pending`.
   `keyword_index_tokenizer_mismatch` or `keyword_index_tokenizer_unknown` can still be there until
   the rebuild. A clean `mm status` in a shell says nothing about the servers.
4. For `unicode61`, skip this step if a tokenizer repair already rebuilt the index on a release later
   than 0.8.0, its reply passes step 5, and no process has written to the store with another
   tokenizer since. For `kiwipiepy` do not skip it: the reply does not name the version.
   Rely on that reply: `keyword_index_no_prefix_index` can be absent for other reasons.

   Otherwise rebuild once, from one of those servers through an MCP client that permits `mem_do`
   (the OpenCode plugin denies it by default). Use a shell instead only if `mm status` there
   passes the same check and no environment variable sets the tokenizer there: with one,
   `mm config set` can remove the value you saved in step 2. Both commands request a rebuild even
   when the value is unchanged.

   | From | `unicode61` | `kiwipiepy` |
   |------|-------------|-------------|
   | MCP client | `mem_do(action="config", params={"key": "search.tokenizer", "value": "unicode61"})` | `mem_do(action="config", params={"key": "search.tokenizer", "value": "kiwipiepy"})` |
   | Shell | `mm config set search.tokenizer unicode61` | `mm config set search.tokenizer kiwipiepy` |

5. Read the reply. It must say `FTS index rebuilt with` the tokenizer from step 1, with no
   fallback warning. Then check `mem_status` on each MCP server again. If one still shows
   `keyword_index_tokenizer_mismatch`, first repeat step 3 for that server. If it passes, a process
   with another tokenizer or kiwipiepy version has written since, or this server got another
   kiwipiepy version after the rebuild: go back to step 2.

A running `mm web` also rebuilds on `POST /api/fts-rebuild`, with the tokenizer configured there,
and returns the outcome in `tokenizer` and `warning`. It accepts requests from this machine only,
and by default they need the Web UI's CSRF token. No status report covers that process, so prefer
step 4.

The rebuild holds the store's write lock while it runs (about 9 seconds for 72,000 chunks with
`unicode61` and 54 seconds with `kiwipiepy` on one machine); other processes' writes wait for it
and can fail if it takes longer than their timeout. It also discards FTS5 settings stored in the
table by hand, such as a custom `rank`.

### Japanese and Chinese text in the keyword index

Japanese and Chinese are written without spaces, and `unicode61` reads a run of their characters
as one word. The keyword index therefore stores such a run as overlapping pairs of characters:
`東京都の人口` is found by `人口`, by `東京都` and by a whole question that shares pairs with it.
Latin words written against such a run, as in `Redis設定`, are indexed as words of their own.

- A chunk with at least as many Hangul characters as Japanese and Chinese ones is indexed as before.
  A longer Japanese or Chinese phrase inside it is found only from its first character.
- File names are matched as before: a query has to start the way the name, or a word of it, starts.
- A query adds at most 256 such terms. A pasted page matches on its beginning.
- A store set to `kiwipiepy` is not affected.

Chunks indexed by memtomem 0.8.0 or earlier keep their old form until they change or the keyword
index is rebuilt. Until then a query still matches them as typed, but most Japanese and Chinese
questions miss them. They can also drop out of a result they were in: when another chunk holds every
word of the query, chunks that hold only some of them are left out, and a newly indexed chunk can now
be that one. Status does not report this. To bring the whole store up to date,
upgrade every process that opens it, then follow the rebuild steps under
[Prefix index of the keyword table](#prefix-index-of-the-keyword-table), with `unicode61`.
The keyword index grows: 2,000 Japanese and 2,000 Chinese paragraphs took about 2.3 times the space.

## Query Expansion

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_QUERY_EXPANSION__ENABLED` | `false` | Enable query expansion (pre-retrieval) |
| `MEMTOMEM_QUERY_EXPANSION__MAX_TERMS` | `3` | Maximum terms to add to the query |
| `MEMTOMEM_QUERY_EXPANSION__STRATEGY` | `tags` | `tags`, `headings`, `both`, or `llm` |

The `llm` strategy uses an LLM to generate semantic synonyms (requires `MEMTOMEM_LLM__ENABLED=true`). Other strategies use index metadata and do not need LLM. See [LLM Providers](llm-providers.md).

Tag and heading expansion respect the search's scope, project and namespace boundaries: a `scope="user"` search inside a project does not draw terms from that project's tiers, and a default search does not draw them from hidden system namespaces. The search's other filters (source, tag, time) do not constrain expansion.

## Context Window

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_CONTEXT_WINDOW__ENABLED` | `false` | Enable context expansion for all searches |
| `MEMTOMEM_CONTEXT_WINDOW__WINDOW_SIZE` | `2` | Number of adjacent chunks (±N) to include |

When enabled, search results include surrounding chunks from the same source file. Also available per-call via `mem_search(context_window=N)` or `mem_do(action="expand", params={"chunk_id": "...", "window": 2})`.

Surrounding chunks are screened by the same visibility rules as the results
themselves: chunks in a hidden system namespace (`search.system_namespace_prefixes`),
outside the current project scope, or outside their validity window are not
returned as context. Naming a namespace or scope explicitly makes its chunks
visible as context too. `mem_do(action="expand", ...)` applies the default rules
regardless of which chunk id it is given, so expanding a chunk in a hidden
namespace returns that chunk with little or no context — reach for
`mem_search(namespace=...)` instead. Selection filters — `tag_filter`, chunk types, created-date
bounds — apply only to the matched result, not to what surrounds it.

A search also leaves out the context rows it would not return as results
because of their source: rows of a file it holds back (for example because the
file went missing or could not be read) or that is waiting for a check, and
consolidation summaries whose original note is in that state.
`mem_do(action="expand", ...)` still shows those rows, because it reads by chunk
id and they stay readable that way for recovery. The one exception is a file
held because its content was refused for a secret: its rows are hidden from
both.

## Indexing

For exact limits, code context, generic exclusions and migration previews, see
[Bounded chunking](bounded-chunking.md).

### `memory_dirs` — reactive watch vs one-shot seed

`indexing.memory_dirs` is the source-of-truth list for the file watcher
that the running MCP server (`memtomem-server`) starts on boot. The
watcher is **reactive** — it
reindexes files when the filesystem emits modify / create / move events
for paths under these directories. When a burst of events overflows its
1,000-event queue, it rescans that root once the burst settles and replays
the dropped deletes, so no changed file is left stale. Pre-existing files
on disk at the time the watcher starts are **NOT auto-scanned**; you seed
them once with either

- `mm index <dir>` from the CLI, or
- the **Reindex** button per memory_dir in `mm web`.

Both paths are idempotent: chunks are content-hashed, so unchanged files
are skipped on re-runs. This is why the `mm init` wizard's `Next steps`
prints `mm index {memory_dir}` as step 1 — once seeded, subsequent edits
flow through the watcher automatically (as long as the MCP server is
running).

> **Adding a folder via the Web UI** registers and indexes in one call:
> `POST /api/memory-dirs/add` defaults to `auto_index=true`, so the
> watcher sees the directory **and** the existing files are seeded
> immediately. Pass `auto_index=false` if you want register-only
> behavior (config-write without the seed scan) — useful for staging a
> large folder before a controlled `mm index` run.

An **empty list** (`"memory_dirs": []`, set by editing `config.json` or
via the env override) is a valid "index nothing" state — useful for
keeping a throwaway server's file watcher off your live memory
directories. Search and project-tier operations keep working, and read
tools such as `mem_context_compose` return no user-tier pinned
blocks. Writes that need the user-tier base directory (`mem_add`
without a project scope, `mem_pinned_set`, approving a review
candidate) refuse with a configuration error naming
`indexing.memory_dirs` instead of writing anywhere else.

Source paths are stored as written on Linux and Windows. Only macOS folds a
path's Unicode form to NFC, because there an NFC and an NFD spelling name one
directory. Before 0.6.5 every platform folded, so on ext4 or NTFS a file
under an NFD-named directory (such as a `café/` typed with a combining
accent) was keyed by a path that does not exist. After upgrading on those
platforms, preview the stale rows with `mm gc orphan-sources`, remove them
with `mm gc orphan-sources --apply`, and re-index the directory so each file
is added under its own path. Where NFC and NFD siblings had been merged into
one row, that row belongs to the NFC file and may keep the NFD file's
namespace; delete that source and index it again to reset it.

### `read_only_memory_dirs` — index it, never write it

`indexing.read_only_memory_dirs` holds index roots memtomem reads but
never writes: an Obsidian vault, a docs checkout, any directory whose
files another tool owns. They are discovered, watched, indexed and
searched exactly like `memory_dirs` — read-only constrains who may
*rewrite* the files, not whether they are findable. `mm status` lists
them under *Read-only roots* (omitted when none are set), and
`mm status --json` includes the resolved paths as
`config.read_only_memory_dirs`.

What refuses, and what does not:

- **Chunk edit and delete** — `mem_edit` / `mem_delete` return a
  `source_read_only` error; the Web UI's chunk edit and delete answer
  HTTP 409.
- **Every write that adds a memory entry** — `mem_add` and batch add,
  `mm add`, the memory shell, `mm agent share`, review approval, the web
  `POST /api/add` and scratch promotion, and the LangGraph integration all
  refuse a destination under a read-only root, the same way they already
  refuse one that indexing would skip.
- **Writers that replace a whole file** — Notion and Obsidian imports,
  `mem_fetch`, uploads and session archives refuse the target and
  report it (the import tools count it as *"under a read-only index
  root"*, separately from an excluded or symlinked target, because the
  remedy differs).
- **Pinned context** — `mem_pinned_set` and its delete refuse a protected
  destination. Reads are unaffected, so context composition keeps working.
- **A symlink does not get around it.** The check resolves the whole path,
  so a link inside a writable directory that points into a protected root
  is refused. Disjointness between the configured roots is not what the
  protection rests on.
- **`mm memory doctor --fix`** skips a protected root and exits non-zero,
  since repairing a provider index means rewriting it. The root is still
  *inspected* and reported.
- **Not covered**, deliberately: memtomem's own export directory
  (`~/.memtomem/exports/`, where `mem_export` writes); the canonical artifact
  Store that `mm context` manages; and the host-global wiki
  (`~/.memtomem-wiki`). Those are separate stores with their own roots and
  their own commands — read-only governs memtomem's *memory* writes, not
  every path you can point it at. Protecting one of them by listing it in
  `read_only_memory_dirs` will not stop `mm context` or `mm wiki` from
  writing it.

Edit the file in the tool that manages it, then reindex it as the error
message suggests.

```json
{
  "indexing": {
    "memory_dirs": ["~/.memtomem/memories"],
    "read_only_memory_dirs": ["~/Documents/ObsidianVault"]
  }
}
```

Two rules are worth knowing before you set it:

- **A read-only root may not overlap a writable one.** Startup refuses a
  configuration where a `read_only_memory_dirs` entry is the same as, is
  inside, or contains an entry in `memory_dirs` or
  `project_memory_dirs` — listing a directory as both writable and
  protected is a contradiction, and hearing about it once at startup
  beats a stream of refused writes. This is a configuration check, not
  the enforcement: every write destination is checked directly, which is
  what covers the cases disjointness cannot see (a symlink in a writable
  directory pointing into a protected one, or a path derived without
  being registered at all). Sibling directories that merely share a
  prefix (`~/vault` and `~/vault2`) are disjoint and both allowed.
  Adding an overlapping directory in the Web UI is refused with HTTP 409.
  While an environment variable replaces the protected list, the saved
  entries it hides count too, for the new directory and for every other
  one the save would write. Removing a directory whose remaining list
  would save an overlap is refused the same way; removing the
  overlapping directory itself stays allowed when nothing left overlaps.
  If the saved protected list cannot be read without the variable, for
  example because it already overlaps a saved memory directory, every
  add or remove is refused. The check covers only this
  overlap, not whether the rest of the configuration loads. A
  `MEMTOMEM_INDEXING` value is checked with only its `read_only_memory_dirs`
  key removed, so unsetting the whole variable can still give a different
  result. When that value and `MEMTOMEM_INDEXING__READ_ONLY_MEMORY_DIRS` both
  carry a list, the check misses an overlap that appears after only one of
  them is unset.
  `mm mem init` refuses such a project tier before it writes anything, and
  names the protected entry. Saved entries that a variable hides count here
  too, within the same limits, and so does every root in use that the
  registration would copy because `config.json` holds no
  `project_memory_dirs` list. It also stops when the configuration does not
  load, with the variable or without it. Protection in a `config.d` file that
  cannot be read is not seen.
- **A configuration that asks for protection and fails to load is
  fatal.** An invalid `[indexing]` section is normally warned about and
  ignored, but ignoring one that set `read_only_memory_dirs` would leave
  the process running with no protection at all — so that case refuses
  to start instead. A malformed value (anything other than a list) is
  refused the same way; an explicit `[]` is fine and means "none".
- **Protection begins when each writer picks up the config.** If you are
  turning an already-indexed directory read-only, restart every running
  writer after editing the config — the MCP server, `mm web`, and any
  scheduler. A process holding the old configuration keeps answering from
  it. Two details worth being precise about, because "it reloads
  eventually" is not the same as "it is protected now":
  - The MCP server re-reads the file on its next memory operation and
    installs the root lists together, so protection arrives with the first
    memory operation after the edit. A call that answers without the store,
    such as `mem_do(action="help")`, does not re-read it.
  - `mm web` reloads on config-related requests (for example
    `GET /api/config`), **not** on the chunk edit/delete routes. Editing
    the config on disk and immediately deleting a chunk can still use the
    old policy. Restart `mm web`, or load the Configuration page once,
    before relying on the change.

  Chunks indexed before the change are protected as soon as the writer
  reloads — the gate asks the configuration, not the `source_read_only`
  flag stored on the chunk.

To move a vault to a different path, change the entry and reindex; there
is no in-place retarget.

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_INDEXING__MEMORY_DIRS` | `["~/.memtomem/memories"]` (+ provider folders selected in `mm init`) | Directories watched for reactive re-index (see above) |
| `MEMTOMEM_INDEXING__READ_ONLY_MEMORY_DIRS` | `[]` | Index roots memtomem indexes and searches but never rewrites (see above); must be disjoint from the writable roots |
| `MEMTOMEM_INDEXING__RETAIN_MISSING_DIRS` | `[]` | Directories whose files, once missing on disk, stay searchable instead of being held; see below |
| `MEMTOMEM_INDEXING__SUPPORTED_EXTENSIONS` | `[".md",".json",".yaml",".yml",".toml",".py",".pyi",".js",".jsx",".mjs",".cjs",".ts",".tsx",".mts",".cts",".go",".rs",".java",".c",".h",".cpp",".hpp",".cs",".kt",".swift",".rb",".sh"]` | File types accepted by the indexer, file watcher, and Web UI upload (case-insensitive; `.lock`, `.tmp`, `.bak` are always rejected) |
| `MEMTOMEM_INDEXING__WATCHER_BACKEND` | `auto` | Watch backend: `auto` uses polling on macOS and native events elsewhere; set `native` or `polling` to override. A running MCP server applies a change on its next memory operation |
| `MEMTOMEM_INDEXING__WATCHER_POLL_INTERVAL_MS` | `10000` | How often the polling backend rescans the watched directories, 100–60000 ms; the native backend ignores it. A shorter interval picks an edit up sooner and costs more CPU while idle, in every server process that watches. A change that is undone again between two scans (a file created and deleted, or edited in place and restored with the same size and modification time) is not seen. Read when the watcher builds its observer: restart the server to apply a change |
| `MEMTOMEM_INDEXING__MAX_CHUNK_TOKENS` | `512` | Approximate packing preference; use the hard limit for an exact ceiling |
| `MEMTOMEM_INDEXING__HARD_MAX_CHUNK_TOKENS` | `0` | Exact body ceiling (`0` disables); requires a matching local tokenizer |
| `MEMTOMEM_INDEXING__CHUNK_TOKENIZER_PATH` | empty | Local embedding-model `tokenizer.json`; no model download |
| `MEMTOMEM_INDEXING__CHUNK_CONTEXT_TOKENS` | `512` | Separate heading/description budget |
| `MEMTOMEM_INDEXING__CHUNK_MODEL_TOKENS` | `8192` | Composed retrieval input ceiling, including special tokens |
| `MEMTOMEM_INDEXING__ENRICH_CHUNK_CONTEXT` | `false` | Optional cached LLM descriptions; requires hard-budget mode |
| `MEMTOMEM_INDEXING__ENRICH_MARKDOWN_CODE_FENCES` | `false` | Opt-in Markdown code-fence enrichment: records the section's `# H1 > ## H2` breadcrumb plus normalized fence languages (`py` → `python`), declared `Symbols:`, and referenced compound `Identifiers:` in `retrieval_context` (re-index with `mm index` after toggling) |
| `MEMTOMEM_INDEXING__MIN_CHUNK_TOKENS` | `128` | Merge threshold for short chunks |
| `MEMTOMEM_INDEXING__CHUNK_OVERLAP_TOKENS` | `0` | Token overlap between adjacent chunks |
| `MEMTOMEM_INDEXING__STRUCTURED_CHUNK_MODE` | `original` | JSON/YAML/TOML chunking: `original` or `recursive` |
| `MEMTOMEM_INDEXING__PARAGRAPH_SPLIT_THRESHOLD` | `800` | Split long prose into paragraphs above this token count (must be ≥ 0) |
| `MEMTOMEM_INDEXING__EXCLUDE_PATTERNS` | `[]` | Pathspec (gitignore-style) globs for files the indexer should skip |
| `MEMTOMEM_INDEXING__STARTUP_BACKFILL` | `false` | When `true`, `mm web` runs a one-shot backfill scan over `memory_dirs` on boot to catch files added while the server was down. Off by default — multi-minute embed jobs blocked the server on a multi-GB memory_dir during 0.1.24 testing, so the wizard offers it as opt-in. `mm index <dir>` and the Web UI per-dir Reindex button cover ad-hoc backfills idempotently without flipping this. |
| `MEMTOMEM_INDEXING__TARGET_CHUNK_TOKENS` | `384` | Pass-2 semantic-packing target chunk size; `0` disables packing |
| `MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS` | `[]` | Additional project-tier index roots (ADR-0011); APPEND-merged across `config.d/` fragments. Register per-project with `mm mem init` (run from the project root; a running MCP server picks the new tier up on its next memory operation, and `mm web` the next time its page loads). Deliberately outside `mm config set`/`unset` — to deregister, edit `indexing.project_memory_dirs` in `~/.memtomem/config.json` directly |
| `MEMTOMEM_INDEXING__AUTO_SUMMARIZE` | `false` | Generate a per-source LLM summary chunk at index time (requires LLM enabled) |
| `MEMTOMEM_INDEXING__EXTRACT_ENTITIES` | `true` | Extract entities (person, date, decision, action_item, technology, concept) for every chunk the indexer writes, populating `chunk_entities`. Regex only — stdlib patterns, no model and no network, so it costs microseconds next to the embedding call on the same write. The LLM extractor stays opt-in via `mem_entity_scan(overwrite=True)`. Governs every write path that stores new content — the indexer, bundle imports, and consolidation summaries. Turning this off leaves the table at whatever a scan last wrote |
| `MEMTOMEM_INDEXING__SUMMARY_LANGUAGE` | `en` | Language for auto-generated per-source summaries |
| `MEMTOMEM_INDEXING__SUMMARY_MAX_INPUT_CHARS` | `3000` | Clamp the leading source body to this many characters before generating the per-source summary |
| `MEMTOMEM_INDEXING__SUMMARY_MAX_TOKENS` | `256` | Output token cap for each per-source summary |

### `retain_missing_dirs` — keep chunks after their files vanish

Some memory directories belong to tools that delete their own files:
Claude Code removes old `~/.claude/plans/*.md`, Codex rewrites
`~/.codex/memories/`. Once such a file is gone, its indexed chunks are the
only copy left. By default memtomem treats a missing file as possibly
unavailable (a disconnected drive, a cloud folder mid-sync) and **holds**
its chunks: they stay in the database but leave ordinary search until the
file returns or you purge them.

`indexing.retain_missing_dirs` lists directories where a missing file
means "archived" instead:

```json
{
  "indexing": {
    "memory_dirs": ["~/.claude/plans", "~/.codex/memories"],
    "retain_missing_dirs": ["~/.claude/plans", "~/.codex/memories"]
  }
}
```

- **It applies only to files that are also under an index root.** Listing a
  directory here does not index it; it changes what happens to files that
  are indexed under it.
- **Only confirmed absence counts.** A file that is gone (no such file) stays
  searchable. A file that exists but cannot be read, or a drive that is
  unavailable, is held as before, and so is a file whose content the
  redaction guard refused. A path that now holds a directory is not an
  archive either: as before, its chunks are deleted (or held, when the
  change lands between memtomem's check and its read).
- **It is not offered for purge.** `mm gc orphan-sources`,
  `mem_cleanup_orphans` and `mm gc orphan-projects` leave these sources out
  and say how many they kept. To drop them, remove the directory from this
  list first.
- **Reports call them archived.** `mm status` shows an `Archived` count and
  `mm memory doctor` an `archived_source` finding (info, exit code `0`)
  instead of `stale_source`.
- **Holds placed before you set it are lifted** by the running server's
  held-source recheck (100 sources every five minutes, sooner after a config
  change) or by a compaction run. Plain CLI commands start neither, so
  without a server run one compaction:
  `mm schedule add --job compaction --cron "0 4 * * *"`, then
  `mm schedule run-now <id>` with the id it prints.
- **A rename inside such a directory keeps both paths.** The old path's
  chunks stay as an archive next to the new file's, so search can return
  the text twice.
- **Archived chunks cannot be edited**, since there is no file to rewrite:
  `mem_edit` and the web editor refuse with `source_missing` (or, when the
  whole directory is gone, a "source directory has been removed" error).
  Deleting one is allowed: `mem_delete(chunk_id=)` and the web UI's chunk
  delete remove that chunk from the index and leave the source file
  untouched.

### Lock sidecars (`.<name>.lock`)

Indexing takes a **cross-process lock**. For writable managed files
this includes an empty sibling named `.<name>.lock`. For example,
`notes.md` is locked through `.notes.md.lock` beside it. Locking the data
file directly does not work: a writer that replaces the file swaps its
inode mid-operation, and every lock held on the old inode goes stale. The
sidecar is never replaced, so its inode is stable.

The sidecar sits beside the **resolved** file, so a symlinked source is locked
next to its target. That is also what makes a symlink and its target share one
lock instead of two. A target outside the directories listed below gets no
new adjacent sidecar. Its runtime lock is described below.

These files are created with mode `0600`, stay empty, and are **left in place
on purpose**. memtomem never deletes them: removing a sidecar while any
memtomem process might take it re-introduces exactly the race the lock exists
to prevent, since two processes would then lock two different files under one
path and both believe they hold it.

Indexing a `read_only_memory_dirs` root and changing the namespaces of its
chunks leave its directory entries untouched. This also works on a read-only
mount or a directory with mode `0555`. An adjacent lock from an earlier
indexing run is opened read-only and remains in place.

You will see new adjacent sidecars in writable `memory_dirs`, project memory
tiers and the upload directory, however the file was
indexed (the watcher, `mm index <path>`, a Reindex from the Web UI). That
includes a source repository you registered as one of them. A directory scan
there leaves one next to each file it selects
for indexing, which is the overlap between `indexing.supported_extensions` and
the extensions a chunker is registered for. With the default settings that
overlap is the whole default list, `.md`, `.json`, `.yaml`, `.yml`, `.toml`,
`.py`, `.pyi`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.ts`, `.tsx`, `.mts`, `.cts`,
`.go`, `.rs`, `.java`, `.c`, `.h`, `.cpp`, `.hpp`, `.cs`, `.kt`, `.swift`,
`.rb` and `.sh`, so an indexed code repository picks up sidecars next to its
source files too. The code chunkers are always registered: without the
`memtomem[code]` extra a code file is still indexed, and gets its sidecar, but
is split differently. Naming a single file directly (`mm index <file>`) locks it
before that check, so it leaves a sidecar even for an extension no chunker
handles. The chunkers also register additional opt-in extensions (`.markdown`,
`.rst`, `.cc`, `.cxx`, `.hh`, `.hxx`, `.kts`, `.bash`, `.zsh`, plus curated
web/infra/language code extensions such as `.php`, `.scala`, `.dart`, `.lua`,
`.sql`, `.css`, `.html`, `.vue`, `.svelte`, `.proto`, `.tf`, `.hcl`, `.graphql`,
`.xml`, `.zig`, `.ps1`): direct `mm index <file>` indexes them immediately,
while directory scans and Web UI uploads require adding them to
`indexing.supported_extensions`. Any other UTF-8 text/code extension you
explicitly add to `indexing.supported_extensions` (for example `.txt` or `.org`)
automatically uses the generic block/line chunker.
`IndexEngine` rejects files with NUL bytes in the first 8,192 bytes and decodes
non-UTF-8 text with replacement characters, so only opt in UTF-8 text/code
extensions. Existing installations that saved an explicit
`indexing.supported_extensions` list in `config.json` keep their curated list
until you Reset the field in Web UI Settings or update `config.json`.

Sidecars are never indexed themselves:
`.lock` is not a supported extension (nor are `.tmp` or `.bak`, which memtomem
uses for atomic writes and backups; they are rejected on write surfaces and
dropped with a warning if present in `config.json`).

**Runtime locks.** `mm index <path>` and the MCP `mem_index` tool accept any
path. Renaming or assigning a namespace locks whichever files its chunks came
from. In a read-only or unmanaged directory these operations create no
adjacent sidecar. Memory-file writers that acquire the adjacent sidecar take
the same per-user runtime lock first. This includes a LangChain projection's
first write, even if another process indexes that projection as read-only.
The lock is named by a digest of the resolved source path in
`/tmp/memtomem-<euid>/source-locks/` on POSIX or `source-locks\` under
`<LocalAppData>\Temp\memtomem-0\` on Windows. If this lock cannot be
acquired, the operation fails. Keep the runtime directory available to all
processes of the user, and keep its locks in place while they are running.

**Sharing and upgrades.** Listing a root in `read_only_memory_dirs` explicitly
selects existing-sidecar-only indexing. Concurrent writes to this root by a
memtomem process outside the runtime lock's domain are **unsupported**. This
includes older versions that use only the adjacent lock, other OS users or
hosts, and processes with different runtime directories or mount paths.
Pre-creating sidecars from the writable side can mitigate risk for peers
that use them on a filesystem supporting advisory locks.

**Keep them out of version control.** Add the pattern to the repository's
`.gitignore`, or to your global excludes file
(`git config --global core.excludesFile`):

```gitignore
# memtomem cross-process lock sidecars
.*.lock
```

The leading dot is required and is what makes the rule safe: it matches
`.notes.md.lock` but not a tracked `uv.lock` or `package-lock.json`.

**Deleting them.** Do not mass-delete sidecars while an MCP server, `mm web`,
or any `mm` command may be running. To remove a known memtomem sidecar
manually, stop every process that can use it and keep them stopped until
cleanup finishes. On a shared directory this includes other hosts and users.
The next operation that needs the sidecar recreates it. Other tools can use
the same naming pattern, so use `.*.lock` only as an ignore rule.
The [sidecar design proposal](../adr/0047-memory-file-lock-sidecars.md)
explains why memtomem has no cleanup command and when it uses a detached lock.

### Exclude patterns

`indexing.exclude_patterns` is a `list[str]` of pathspec/gitignore-style
globs evaluated against each file's **resolved absolute path** and against its
path **relative to each configured index root** that contains it (`memory_dirs`,
`project_memory_dirs` and `read_only_memory_dirs` entries); a match on
either excludes the file, and matching ignores case. Built-in denylists for credentials and noise (`oauth_creds.json`,
`*.pem`, `**/.ssh/**`, etc.) are always applied on top — user patterns can
extend them but cannot override them.

Save the following as `~/.memtomem/config.d/noise.json` (APPEND
semantics — fragments layer on top of the defaults, they don't replace
them):

```json
{
  "indexing": {
    "exclude_patterns": [
      "**/subagents/**",
      "**/antigravity-browser-profile/**",
      "**/.gemini/**/*.json",
      "**/.obsidian/**"
    ]
  }
}
```

| Pattern | Why |
|---|---|
| `**/subagents/**` | Claude Code subagent metadata |
| `**/antigravity-browser-profile/**` | Antigravity browser profile data |
| `**/.gemini/**/*.json` | Defensive — only relevant if you manually add `~/.gemini/` to `memory_dirs` |
| `**/.obsidian/**` | Obsidian vault metadata (`workspace.json`, plugin state) when a vault is itself a `memory_dir` |

The fragment loader uses strict `json.loads`, so the file must be pure
JSON — no `//` comments, no trailing commas, no `jsonc` extensions.

`mm config set indexing.exclude_patterns` takes either spelling — a JSON
array (`'["**/subagents/**", "*.log"]'`) or a comma list
(`'**/subagents/**,*.log'`). A value that starts with `[`, ends with `]`,
and contains a `"` but isn't valid JSON is rejected rather than stored —
that shape is a botched array, and storing it would produce a pattern that
can never match. Anything else stays a literal pattern, so gitignore
character classes such as `[abc]*.log` and `["abc]*.log` keep working.

A value that reads as both — `'["a"]'` is a JSON array *and* a character
class matching the single character `a` or `"` — is taken as JSON. To store
such a pattern verbatim, wrap it in a JSON array of its own:
`'["[\"a\"]"]'`.

> **Caveats:**
> - **Not retroactive.** Adding a pattern only stops *future* indexing. Files
>   already in the index stay until you remove them with
>   `mem_do(action="delete", params={"source_file": "<path>"})`. Force re-index
>   alone (`mem_index force=true`) does not prune.
> - **Several paths are tried.** A pattern is matched against the file's
>   resolved absolute path and against its path relative to each configured
>   index root that contains the file, so `**/*.json` matches through any of them.
>   To exclude some directories and keep siblings that hold the same file
>   names, name the part of the absolute path that differs:
>   `**/.claude/projects/-Users-olduser-*/**` excludes every project folder
>   whose name starts with `-Users-olduser-` and none of the others.

### Nested git worktrees

A git worktree checked out *inside* something you index — `<repo>/.worktrees/x`,
`<repo>/.claude/worktrees/x` — is skipped. It is a second checkout of a tree
that is already indexed, so every source file in it would be stored a second
time under a different path, crowding search results with the same content and
filling the near-duplicate scan with pairs that cannot be resolved (re-indexing
recreates whichever copy you delete).

The test is what git writes, not the directory name: a `.git` **file** whose
`gitdir:` target holds a `gitdir` backlink pointing back at that same file. A
**submodule** has no such backlink and keeps being indexed, and so does an
ordinary nested clone, whose `.git` is a directory. A worktree created in a
container or remote sandbox points at a `.git/worktrees/<name>` directory that
does not exist on this machine, so there is no backlink to read; that shape
counts as a worktree too. A target that exists but cannot be read does not.

"Nested inside" is measured from a bound, the first of these that applies:

| Bound | When | Example |
|---|---|---|
| The configured root that owns the file | the file is under a memory dir | `~/work/repo` is a memory dir |
| The directory being walked | `mm index <dir>`, `mem_index`, the web index routes, outside every memory dir | `mm index ~/work/repo` |
| The nearest enclosing repository (a parent whose `.git` is a directory) | a single file, a hook-driven re-index, `mm purge`, a chunk edit | `mm index ~/work/repo/.worktrees/x/notes.md` |

A worktree strictly between the file and its bound is skipped; the bound itself
never is. So `mm index ~/work/repo/.worktrees/x` indexes that worktree for the
run — nothing lies between — but a later edit to one of its files, or `mm
purge`, judges the file by its enclosing repository and skips or claims it.
Paths are resolved first, so reaching a file through a symlink gives the same
answer.

**To index one durably**, register the worktree as its own root — Sources tab,
or the `mm init` wizard. A registered root owns itself, and an owning root wins
over the other two bounds:

```json
{
  "indexing": {
    "memory_dirs": ["~/work/repo", "~/work/repo/.worktrees/feature"]
  }
}
```

Then `mm index ~/work/repo/.worktrees/feature` to fill it in.

**Rows indexed before this change stay.** The skip runs at indexing time and
does not delete anything; the files are still on disk, so orphan cleanup will
not claim them either. To remove them:

```bash
mm purge --matching-excluded            # dry run: lists what would go
mm purge --matching-excluded --apply    # delete those chunks
```

That selector covers *every* exclusion rule, not only worktrees, so read the
dry-run output before passing `--apply`. Rows of a worktree directory that has
since been deleted are not claimed — there is nothing left on disk to recognise;
remove those with `mem_delete(source_file=...)`.

If purge cannot classify a stored source — most often because a configured
memory dir cannot be resolved, for example a symlink loop, which makes every
source fail — it deletes nothing, even with `--apply`. It lists what could not
be classified on stderr (`"ok": false, "reason": "unclassifiable_sources"` with
`--json`), still reports the matches it did classify, and exits 1.

A stored source whose path now resolves somewhere else (the file became a
symlink after it was indexed, or the path was stored before it was resolved)
is neither judged nor deleted: purge skips it and lists it on stderr, or,
with `--json`, reports it in `moved` and `moved_sample` (present only when
there are any).

**Writes to an excluded file are refused before anything is written.** Chunk
edits and deletes, adds (`mem_add`, `mm add`, the web add, …) and URL fetches
answer `source_excluded` (HTTP 409 from the web edit, delete and add). A web
upload reports `"error": "source_excluded"` for that file and still accepts the
rest; `mem_import_notion` / `mem_import_obsidian` skip each excluded target and
report how many they skipped. Writing the file would succeed but its re-index
would be skipped, so new content would never become searchable and old text would
stay searchable. Remove the matching pattern, or register a nested worktree as
its own memory dir, to write there.

### Project memory from a git worktree

The section above is about what gets indexed. Which project a memory call
belongs to is a separate question. For a linked worktree the answer is:

| Where the worktree is | Its project |
|---|---|
| inside a registered project directory, such as its own main checkout (`<repo>/.claude/worktrees/x`) | that directory's, because it contains the worktree; the deepest one when several do |
| inside no registered project directory (`~/trees/x`), main checkout registered with `mm mem init` | the main checkout's |
| anywhere, with a tier registered in the worktree itself | its own |

Containment is judged first: the main checkout answers only for a worktree
that no registered project directory contains.

So run `mm mem init` once, in the main checkout. An agent working in a
worktree of that repository then reads and writes the same `project_local`
memory, unless the worktree has a tier of its own or sits inside another
registered project directory, as the table says. Running `mm mem init` inside
a worktree gives that worktree a project of its own.

`mem_status` shows which case applies. `Project root:` names the project. When
it was reached through the second row of the table, the report also has a
`Linked worktree:` line under it and `mm status --json` gives
`"project_context_source": "linked_worktree"`.

What it rests on: git records each linked worktree in the main checkout's
`.git/worktrees/`, and memtomem reads that record. A directory counts when the
registered repository lists it and its own `.git` file points back, which is
what makes it a worktree for git too. Not covered: a project registered above
its repository or in a subdirectory of it, a bare repository, a main checkout
whose `.git` is a symlink, and a worktree that was moved without
`git worktree repair`.

Limits to know:

- **From a worktree that resolves to the main checkout, `project_shared`
  writes land in the main checkout.** They are still refused without
  `confirm_project_shared`, and a confirmed one is written to the main
  checkout's working tree, on the branch checked out there, not to the
  worktree's branch. A worktree in the first or third row of the table writes
  to the project named there.
- **An unreadable `.git/worktrees` refuses project-tier reads and binds.** If a
  registered repository's worktree list exists and memtomem cannot read it, a
  read with a project-tier `scope` from outside every registered project
  directory is refused with a message saying so, because the
  directory may be one of that repository's worktrees. `mem_project_bind` on a
  server running in such a directory is refused for the same reason, since a
  binding lasts until the server restarts. Other calls there
  behave as they do outside any project: a default read covers the user tier,
  and a `project_local` write is refused for want of a project.
- **A worktree that two registered projects both list belongs to neither.**
  That takes two registered directories that reach one git directory, as a
  repository bind-mounted at a second path and registered under both does.
  It applies where the second row of the table would: a worktree inside a
  registered project directory still belongs to that directory, and a
  worktree nested in the contested one, listed by one project only, belongs
  to that project. From the contested worktree a read with a project-tier
  `scope` and
  `mem_project_bind` are refused with a message saying so, and other calls
  behave as they do outside any project. Keep one of the two in
  `indexing.project_memory_dirs`.
- **The project workflows need the worktree's top.** `brief`, `harvest` and
  `handoff` ask the server which project their Git root is in, with
  `mem_status(project_dir=...)`, and use the main checkout's memory in every row
  of the table that names it. They stop in a separate repository kept inside a
  registered directory or inside a worktree: it is in that project's directory,
  and it is not that project's repository.
- **One list of handoffs.** All worktrees that share a project share its
  handoffs. Resume asks before it acts on one saved in another checkout.

### Provider memory folders

memtomem can index AI tool memory folders alongside your notes directory. Which
command and preset you run decides whether it does:

- `mm setup` includes every category it finds, with either preset.
- `mm init` with the English or Korean preset includes every category it finds.
- `mm init --preset minimal` includes none, unless you name one with
  `--include-provider <category>`.
- `mm init --advanced` lists the folders it finds and asks about each category.

To leave them out, run `mm init --preset minimal` or `mm init --advanced` instead
of `mm setup`.

| Category | Source | Scope |
|----------|--------|-------|
| `claude-memory` | `~/.claude/projects/<project>/memory/` | Claude Code per-project auto-memory ([official docs](https://code.claude.com/docs/en/memory)) |
| `claude-plans` | `~/.claude/plans/` | Claude Code plan files (local convention) |
| `codex` | `~/.codex/memories/` | Codex memories ([official docs](https://learn.chatgpt.com/docs/customization/memories)) |

#### How provider memory namespaces map back to each tool

`mm init` adds namespace rules so provider memory folders stay searchable by
origin instead of collapsing into one generic namespace. These are memtomem
indexing labels; they do not replace each tool's own memory or instruction
scope model.

| Tool | Upstream memory shape | memtomem namespace shape |
|------|-----------------------|--------------------------|
| Claude Code | Auto memory is per repository at `~/.claude/projects/<project>/memory/`, with a `MEMORY.md` index plus topic files. Claude also has explicit `CLAUDE.md` / `.claude/rules/` instruction scopes. | `claude:<project>` via the `<project>` folder above `memory/`. `MEMORY.md` is treated as a provider index file, so the topic files carry most searchable detail. |
| Codex | Generated memories live under `~/.codex/memories/` and include summaries, durable entries, recent inputs, and supporting evidence from prior threads ([official docs](https://learn.chatgpt.com/docs/customization/memories)). | `codex:rollout_summaries` for per-session recap files, `codex:extensions` for ad-hoc/manual note extensions, and `codex:global` for the remaining consolidated top-level memory files. The split follows the on-disk `rollout_summaries/` and `extensions/` subdirectories — an observed layout that Codex's docs don't formally specify, so re-check it if a Codex release reshapes the directory. |
| Antigravity CLI | Successor to Gemini CLI ([transition notice](https://developers.googleblog.com/an-important-update-transitioning-gemini-cli-to-antigravity-cli/)). Its global instructional memory is the single file `~/.gemini/GEMINI.md` — the same hardcoded path the legacy Gemini CLI used ([docs](https://antigravity.google/docs/agent-features)). | Not added as a watched `memory_dirs` provider because the canonical memory surface is a file, not a directory. Use `mm ingest gemini-memory --source ~/.gemini/GEMINI.md` for a one-shot import with `gemini-memory:<slug>` namespaces — the command keeps the `gemini-memory` name because Antigravity's global memory file is still `~/.gemini/GEMINI.md`. |

Accepted categories get appended directly to `indexing.memory_dirs` in
`~/.memtomem/config.json`. Per-project Claude memory subdirs without any
`*.md` files are skipped so empty session scaffolding doesn't pollute your
index. New Claude Code projects created after the wizard runs are **not**
auto-indexed — re-run `mm init`, set `MEMTOMEM_INDEXING__MEMORY_DIRS`,
or add the path from the Web UI when you want them searchable.
(`indexing.memory_dirs` is not a `mm config set` target — only
`mm config unset indexing.memory_dirs` is supported, for clearing a
carried-over path during migration.)

Non-interactive mode supports `--include-provider` (repeatable):

```bash
mm init --non-interactive --include-provider claude-memory --include-provider codex
```

Asking for a category with no detected dirs is a silent no-op, not an
error.

#### Why Gemini is not in the list

Gemini CLI's memory surface is the single file `~/.gemini/GEMINI.md`,
which doesn't fit a `memory_dirs` (directory) abstraction, and the parent
`~/.gemini/` directory contains secrets like `oauth_creds.json`. For
Gemini users — and Antigravity CLI (`agy`) users, which read the same
`~/.gemini/GEMINI.md` — run `mm ingest gemini-memory --source ~/.gemini/GEMINI.md`
for a one-shot import; it applies tool-specific tags and skips the noise.

#### Migrating from `auto_discover` (legacy)

Earlier releases used a runtime flag (`indexing.auto_discover`, default
True) that silently appended provider home directories on every startup.
That flag is now **deprecated** and serves only as a one-shot migration
trigger:

The corresponding compatibility environment variable is
`MEMTOMEM_INDEXING__AUTO_DISCOVER`. Do not add it to new configurations; use
`mm init --include-provider ...` or explicit `memory_dirs` instead.

- If your existing `~/.memtomem/config.json` carries `auto_discover: true`
  (or omits it, in which case it defaults True), the next CLI/server
  startup converts the canonical provider memory dirs that exist on your
  machine into explicit `memory_dirs` entries, then flips the flag to
  False and persists both changes atomically.
- The migration prints a single INFO log line. Subsequent startups see
  `auto_discover: false` and do nothing.
- If `config.json` cannot be used (see [Saving over a broken file](#saving-over-a-broken-file)), the
  file is left as it is, a warning is logged, and the next startup tries again.
- While an environment variable sets `memory_dirs` (`MEMTOMEM_INDEXING__MEMORY_DIRS`, or
  `MEMTOMEM_INDEXING` with that key), the migration waits: it adds no provider directories to
  `memory_dirs` and leaves `config.json` as it is. The next startup without the variable runs it.
- Brand-new installs (no `config.json` yet) skip migration entirely —
  the wizard is the only path that adds provider dirs.

If your old install was indexing `~/.claude/projects/` wholesale (session
JSONL transcripts, staging dirs, etc.), the migration narrows that to the
canonical `*/memory/` subdirs only. The migration only narrows what gets
indexed *going forward* — it does not retroactively delete chunks already
stored from the wider scan. To reclaim those, run `mm purge
--matching-excluded`: it deletes stored chunks whose source the indexer would
now exclude (built-in noise/secret denylist, `indexing.exclude_patterns`,
provider index-file conventions such as a `claude-memory` root's `MEMORY.md`,
and nested git worktrees — see [Nested git worktrees](#nested-git-worktrees)).
It prints a dry-run summary by default; re-run with `--apply` to delete. For
any leftover source the exclude rules don't cover, remove it directly with
`mem_delete(source_file=...)`.

> **Tip:** the `mm ingest claude-memory`, `mm ingest gemini-memory`, and
> `mm ingest codex-memory` commands (each takes a required `--source PATH`)
> apply per-tool tagging and namespace assignment on top of indexing — useful
> when you want richer metadata than the plain `memory_dirs` path-based
> indexing provides.

> **Cloud-sync mounts** (Google Drive Stream, OneDrive Files-On-Demand ON,
> iCloud Optimize Storage) generally do **not** emit fs watcher events to
> macOS/Linux, so the indexer will not auto-pick-up new files placed there
> by the sync client. Either pin the folder offline in your cloud client's
> settings or trigger `mem_index` manually after files appear.

## Rerank (Cross-Encoder)

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_RERANK__ENABLED` | `false` | Enable cross-encoder reranking after fusion |
| `MEMTOMEM_RERANK__PROVIDER` | `fastembed` | `fastembed` (local ONNX), `cohere` (cloud; sends the query and candidate chunk text to Cohere), or `local` (sentence-transformers) |
| `MEMTOMEM_RERANK__MODEL` | `Xenova/ms-marco-MiniLM-L-6-v2` | Reranker model name (provider-specific — see below) |
| `MEMTOMEM_RERANK__OVERSAMPLE` | `2.0` | Candidate-pool multiplier applied to response `top_k` |
| `MEMTOMEM_RERANK__MIN_POOL` | `20` | Lower bound on the candidate pool (floor for small queries) |
| `MEMTOMEM_RERANK__MAX_POOL` | `200` | Ceiling of the oversampled candidate pool (cost cap on oversampling); a larger response `top_k` overrides it |
| `MEMTOMEM_RERANK__API_KEY` | _(empty)_ | API key (required for Cohere) |
| `MEMTOMEM_RERANK__TIMEOUT_S` | `30.0` | Wall-clock bound on one rerank call; on timeout the search falls back to the fused order (read at load time — restart to change) |

Stage 3b reranks results after BM25 and dense vector fusion and before the source filter. Retrieval already applies the tag filter, so the cross-encoder receives only candidates that match the requested tag. The following formula determines the candidate pool size.

```
pool = max(response_top_k, min_pool, min(max_pool, int(oversample * response_top_k)))
```

The pool grows with the requested `top_k`. The minimum gives small requests more candidates, and the maximum limits oversampling for large requests. The pool size never falls below `top_k`, even when `top_k` exceeds `max_pool` or `oversample` is below 1. The `min_pool` setting can increase it further.

If retrieval finds enough matches, the reranker has at least `top_k` candidates to choose from. Its cost therefore continues to grow when `top_k` exceeds `max_pool`. The reranker returns at most `top_k` results regardless of pool size.

If reranking fails at runtime, the pipeline logs a warning and returns up to `top_k` results in the original fused order. Configuration errors, such as an unsupported model or missing fastembed installation, are reported directly.

Some rerankers read English only. A query with letters from a non-Latin script, such as Korean, Japanese or Cyrillic, skips them and keeps the fused order, because the model would rank text it cannot read. A single Greek letter in an English query, as in `50 µs`, does not count, but two in a row, as in `ΔΣ modulator`, do. The rule looks at the query, not at the notes, and it cannot tell English from another language written in Latin letters. It covers these models:

- `fastembed`: `Xenova/ms-marco-MiniLM-L-6-v2` (the default), `Xenova/ms-marco-MiniLM-L-12-v2`, `jinaai/jina-reranker-v1-tiny-en`, `jinaai/jina-reranker-v1-turbo-en`
- `local`: `cross-encoder/ms-marco-MiniLM-L-6-v2`, `cross-encoder/ms-marco-MiniLM-L-12-v2`
- `cohere`: `rerank-english-v3.0`

Every other model reranks all queries. To rerank Korean queries, use a multilingual model.

For English notes, a larger pool can be worth its cost. On 470 LongMemEval_S questions with hybrid search and `top_k=10`, the default model with `min_pool=50` returned all of the evidence for 77% of the questions, against 72% without a reranker. On the machine measured, a pool of 20 added about 0.2 s to a search and a pool of 50 about 0.5 s. Set it with `mm config set rerank.min_pool 50`; `rerank.max_pool` must be at least as large.

Changes to `rerank.enabled`, `rerank.oversample`, `rerank.min_pool`, and `rerank.max_pool` take effect immediately when you use the MCP `mem_config` tool or the Web UI Settings panel in the running process. Turning off `rerank.enabled` affects new searches. Searches already in progress finish with the original reranker.

The `mm config set` command writes only to `config.json`. To change `rerank.provider`, `rerank.model`, or `rerank.api_key`, edit the file directly. Neither `mem_config` nor the Settings panel can change these three fields.

For either kind of file change, `mm web` reads the new settings the next time the Settings panel loads or saves the configuration. Restart each running MCP server to apply the changes there. For example, after `mm config set rerank.enabled false` or `mm config unset rerank.enabled`, a server using Cohere can still send search queries and candidate text to Cohere until you restart it. After the restart, check that `mem_status` on that server shows `Reranker:` as `off`: a `config.d` fragment or a variable in the server's own environment can still turn it on.

To reduce latency, skip reranking **for a single call**. In MCP, pass `rerank=false` to `mem_search` or `mem_context_compose`. In the CLI, pass `--no-rerank` to `mm search` or `mm pinned compose`.

This limits the candidate pool to `top_k` and skips the cross-encoder. The search typically finishes in well under a second, though results may be less precise. Omitting the parameter or passing `true` uses the server setting. Passing `true` has no effect if the server has disabled reranking, or if its model reads English only and the query is in another script.

> **Deprecated:** earlier releases exposed `MEMTOMEM_RERANK__TOP_K` / `rerank.top_k` as an absolute candidate-pool size. The field still loads (legacy configs are migrated to `rerank.min_pool` with a `DeprecationWarning`) but is slated for removal in a future release. Use `rerank.oversample` + `rerank.min_pool` + `rerank.max_pool` instead.

### Provider-specific models

- **`fastembed`** (default): local ONNX via the `memtomem[onnx]` extra — no external service, no PyTorch. Built-in catalog includes `Xenova/ms-marco-MiniLM-L-6-v2` (EN, ~80 MB), `jinaai/jina-reranker-v2-base-multilingual` (multilingual, ~1.1 GB, CC-BY-NC-4.0 non-commercial license), `jinaai/jina-reranker-v1-tiny-en` (EN, 8K context). memtomem registers `onnx-community/gte-multilingual-reranker-base` (multilingual, ~341 MB INT8) itself, so it works without setup. Its base model, `Alibaba-NLP/gte-multilingual-reranker-base`, is Apache-2.0; the community export repository declares no license of its own. Other ONNX exports must be registered via `TextCrossEncoder.add_custom_model()` before the server starts.
- **`cohere`**: Cohere Rerank API (`rerank-english-v3.0`, `rerank-multilingual-v3.0`). Requires `MEMTOMEM_RERANK__API_KEY`.
- **`local`**: sentence-transformers `CrossEncoder` (e.g. `cross-encoder/ms-marco-MiniLM-L-6-v2`). Requires `sentence-transformers` to be installed separately — the `fastembed` provider is usually preferable.

> **Multilingual content:** the default `Xenova/ms-marco-MiniLM-L-6-v2` is English-only, so queries in a non-Latin script are not reranked with it. To rerank Korean, Chinese, Japanese, or other non-English queries, set `MEMTOMEM_RERANK__MODEL=onnx-community/gte-multilingual-reranker-base`. This is the model the `mm init` wizard's multilingual option writes.

The GTE reranker loads `onnx/model_int8.onnx` from revision `ee64367e35a2db0da46bb6497e13a18f8bd585cb`. It first checks the FastEmbed cache and verifies the graph, tokenizer and configuration files against their SHA-256 digests. A complete copy works without a Hub connection, even if it was copied without the Hub's file listing. If runtime files are missing, the loader downloads the pinned revision unless `HF_HUB_OFFLINE=1` is set. If the snapshot cannot be loaded or a checksum fails, search logs the failure and returns the original fused ranking.

To advance the pin, review the new full commit SHA and the digests of all runtime files together. If a later revision adds license information, compare the graph and tokenizer bytes with the reviewed export and confirm the license covers that artifact before changing its attribution.

## Access Frequency Boost

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_ACCESS__ENABLED` | `false` | Enable access-frequency score boost |
| `MEMTOMEM_ACCESS__MAX_BOOST` | `1.5` | Maximum score multiplier (must be ≥ 1.0) |

Frequently accessed chunks get a log-scale score multiplier: 0 accesses → 1.0×, ~10 → ~1.3×, ~100 → max_boost. Runs as Stage 6 in the search pipeline.

## Importance Boost

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_IMPORTANCE__ENABLED` | `false` | Enable multi-factor importance scoring |
| `MEMTOMEM_IMPORTANCE__MAX_BOOST` | `1.5` | Maximum score multiplier (must be ≥ 1.0) |
| `MEMTOMEM_IMPORTANCE__WEIGHTS` | `[0.3, 0.2, 0.3, 0.2]` | Factor weights: `[access, tags, relations, recency]` |

Computes a composite importance score from four factors:

| Factor | Weight (default) | Calculation |
|--------|-------------------|-------------|
| Access count | 0.3 | `log(1 + count)` normalized to ~1.0 at 100 |
| Tag count | 0.2 | `min(tags / 5, 1.0)` — well-tagged = curated |
| Relation count | 0.3 | `log(1 + relations)` normalized to ~1.0 at 20 |
| Recency | 0.2 | Exponential decay (`e^(-0.01 × age_days)`) |

The composite score (0–1) maps to a boost of `[1.0, max_boost]`. Runs as Stage 7 in the search pipeline.

## Entity Match Boost

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_ENTITY_BOOST__ENABLED` | `false` | Enable entity-match score boost |
| `MEMTOMEM_ENTITY_BOOST__MAX_BOOST` | `1.5` | Maximum score multiplier (must be ≥ 1.0) |
| `MEMTOMEM_ENTITY_BOOST__QUERY_ENTITY_TYPES` | `["technology", "person", "date"]` | Entity types extracted from the query |
| `MEMTOMEM_ENTITY_BOOST__MIN_CONFIDENCE` | `0.0` | Ignore stored entities below this confidence (0.0–1.0) |
| `MEMTOMEM_ENTITY_BOOST__SYMBOL_BOOST_ENABLED` | `false` | Opt-in Stage-7b code-symbol boost for code chunks and fenced-code Markdown sections matching code symbols in the query (works independently of `chunk_entities`) |
| `MEMTOMEM_ENTITY_BOOST__SYMBOL_MAX_BOOST` | `1.35` | Maximum score multiplier for the code-symbol boost (must be ≥ 1.0; declared symbols receive full weight, in-code/fence references receive half weight, and plain prose is untouched) |

Entities are extracted from the **query** (regex only — never the LLM, which would
add latency to every search) and matched against the entities stored for each
candidate chunk. The score multiplier is the fraction of query entities the chunk
carries:

```
factor = 1.0 + (max_boost - 1.0) × (matched entities / query entities)
```

So a query mentioning `sqlite` and `@alice` boosts a chunk carrying both by the
full `max_boost`, one carrying only `sqlite` by half of it, and leaves a chunk
carrying neither untouched. Runs as Stage 7b in the search pipeline (after the
importance boost, before MMR).

**Populated at index time.** The indexer extracts entities for every chunk it
writes (`indexing.extract_entities`, on by default), and rewrites them whenever
the chunk's content is re-indexed. Bundle imports and consolidation summaries —
content that never passes through the indexer — extract on their own write
paths, under the same knob. An import writes entities only for the chunks it
genuinely adds: a record whose content the store already has keeps the entities
it has, which may have come from a richer `mem_entity_scan` LLM pass — so coverage tracks the corpus instead of
decaying after a one-off pass. A store last indexed by an older release still
reads empty until [`mem_entity_scan`](reference/organization-maintenance.md)
runs over it or it is re-indexed with `mm index --force` — a plain re-index
skips files whose content has not changed, so it writes no entities for them; the
boost is inert rather than broken over an empty table, and `mem_status` reports
an `entity_boost_no_entities` warning when that is the case. Chunks without
entities are never penalized, only un-boosted.

Valid `query_entity_types` values are `person`, `date`, `decision`, `action_item`,
`technology`, and `concept`. The default omits `decision`/`action_item` (their
patterns are line-anchored and do not fire on short queries) and `concept` (it
requires literal quotes, which BM25 already handles well). The list is order- and
duplicate-insensitive — it is canonicalized to sorted-unique, since extraction
consumes it as a set.

> **Matching is case-insensitive for ASCII only.** Comparison happens in SQLite,
> whose `NOCASE` collation folds `A–Z` and nothing else, so `SQLite` and `sqlite`
> match while `Éclair` and `éclair` do not. Scripts without case (Korean, CJK,
> Arabic) are unaffected. Accented entity values therefore match
> case-sensitively; lifting that needs a normalized stored column rather than a
> wider fold on one side, so it is deliberately out of scope here.

`min_confidence` is a coarse filter, not a calibrated threshold: regex-extracted
entities carry hardcoded per-pattern confidences while LLM-extracted ones carry
model-supplied values. `0.6` is the useful setting — it drops the speculative
PascalCase technology guesses (0.5) while keeping known-term matches (0.9).

> Enabling this boost makes `chunk_entities` a ranking input, so anything that
> changes those rows — a re-index, or a `mem_entity_scan` — changes the Quality
> Lab index fingerprint. That is intended: the ranking genuinely changed. While
> the boost is disabled the rows are not folded in, so index-time extraction on
> a default install leaves fingerprints alone.

## Decay

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_DECAY__ENABLED` | `false` | Enable time-based score decay |
| `MEMTOMEM_DECAY__HALF_LIFE_DAYS` | `30.0` | Days until decay factor = 0.5 |
| `MEMTOMEM_DECAY__EXEMPT_CODE_CHUNKS` | `false` | When `true`, code chunks keep decay factor `1.0` so stable source symbols do not age out alongside prose notes |

## MMR (Maximal Marginal Relevance)

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_MMR__ENABLED` | `false` | Enable result diversification |
| `MEMTOMEM_MMR__LAMBDA_PARAM` | `0.7` | `0.0` = max diversity, `1.0` = pure relevance |

> **When to enable.** Indexes that mix overview + detail files for the same
> topic (e.g. a `MEMORY.md` index plus the underlying `feedback_*.md` files
> it summarizes) tend to surface near-duplicate hits in the top results.
> Turning MMR on with the default `LAMBDA_PARAM=0.7` favors relevance but
> drops obvious duplicates, with negligible cost. memtomem does not dedup
> at index time — see also `mem_dedup_scan` / `mem_dedup_merge`
> ([Reference](reference.md)) for a manual pass on accumulated overlap.

MMR runs after time decay and the access, importance and entity-match boosts,
so it diversifies over the boosted scores and the order it picks is the order
returned.

## Namespace

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_NAMESPACE__DEFAULT_NAMESPACE` | `default` | Default namespace for new chunks |
| `MEMTOMEM_NAMESPACE__ENABLE_AUTO_NS` | `false` | Auto-derive namespace from folder name |
| `MEMTOMEM_NAMESPACE__RULES` | `[]` | Ordered path rules as a JSON array of objects, e.g. `[{"path_glob":"~/notes/**","namespace":"notes"}]` |

`enable_auto_ns=true` uses the file's **immediate parent folder name** as
the namespace, except for files sitting directly in a `memory_dirs` root
(those fall back to `default_namespace`). This works well for shallow
folder trees like `memtomem-memories/team/X.md` → `team`, but produces
low-signal namespaces (`subagents`, `<UUID>`) when applied blindly under
opt-in provider roots like `~/.claude/projects/<project>/memory/`.

A derived name that a search could not find by that exact name is skipped
the same way: one containing `,` or `*`, `!system`, a blank name, or a bare
`agent-runtime` folder. The indexer logs a warning once per setting and name, and moves on
to the next candidate — the next rule, then `auto_ns`, then
`default_namespace`. A `default_namespace` with such a name is skipped too,
and the chunks are stored untagged (`default`).

> **Recommendation.** Filter noise via `exclude_patterns` *before* enabling
> `auto_ns`, otherwise opaque parent-folder names (like a Claude Code
> session UUID) end up as namespaces.

For richer ingestion, prefer the explicit `namespace` argument on
`mem_index` to encode source/tool/content in the namespace itself —
colon-prefix labels group well in the Web UI Sources view:

```
mem_index(path="~/Library/CloudStorage/.../memtomem-memories/team",
          namespace="gdrive:team")
mem_index(path="~/.claude/projects/<...>/memory",
          namespace="claude:memory")
```

### Namespace rules (path-based auto-tagging)

Instead of passing `namespace=` on every `mem_index` call, declare
path → namespace rules in your config so the indexer applies them
automatically. Rules match **before** `enable_auto_ns` and lose to an
explicit `namespace` argument.

Example `~/.memtomem/config.d/10-namespace-rules.json`:

```json
{
  "namespace": {
    "rules": [
      { "path_glob": "~/.claude/projects/*/memory/**",      "namespace": "claude:memory" },
      { "path_glob": "~/.claude/projects/*/*/subagents/**", "namespace": "claude:subagents" },
      { "path_glob": "~/.codex/memories/rollout_summaries/**", "namespace": "codex:rollout_summaries" },
      { "path_glob": "~/.codex/memories/extensions/**",        "namespace": "codex:extensions" },
      { "path_glob": "~/.codex/memories/**",                   "namespace": "codex:global" },
      { "path_glob": "~/.gemini/**",                        "namespace": "gemini:{parent}" },
      { "path_glob": "~/Library/CloudStorage/GoogleDrive-*/**/memtomem-memories/*/**",
        "namespace": "gdrive:{parent}" }
    ]
  }
}
```

**Semantics:**

- Patterns use **gitignore syntax** (`**` for recursive, `*` for a
  single segment). Leading `~/` is expanded at load time.
- Matching is **case-insensitive** and runs against the absolute
  resolved file path — the same engine as `indexing.exclude_patterns`.
- **First match wins.** Order rules from most specific to least within
  a fragment.
- `{parent}` in the namespace string expands to the immediate parent
  folder name. If that name would be empty, or the expanded namespace is
  one a search could not find by name (it contains `,` or `*`, or is
  `!system`), the rule is skipped and the next rule / `auto_ns` /
  `default_namespace` is tried.
- Merge strategy is **APPEND**: multiple `config.d/*.json` fragments
  contribute rules without overwriting. **Fragments load in
  alphabetical filename order**, so use numeric prefixes
  (`10-claude.json`, `20-gdrive.json`, `99-override.json`) to control
  precedence across fragments.
- Placeholder whitelist: `{parent}` (the immediate parent folder, equivalent
  to `{ancestor:0}`) and `{ancestor:N}` (the folder `N` levels above the
  immediate parent — `{ancestor:0}` is the parent, `{ancestor:1}` the
  grandparent) are supported. Unknown placeholders (e.g. `{unknown}`), or a
  non-integer / negative `ancestor` index, cause config load to fail so typos
  are caught at startup.
- `mm config set`, web `PATCH /api/config` and `mem_config` refuse a rule whose
  `namespace`, with each placeholder filled in, is a name a search could not
  find by name (it contains `,` or `*`, or is `!system`), and the same for
  `default_namespace`. A config file that already holds one still loads.

**Verifying your rules:**

```bash
# Show effective config including merged rules:
mm config show | grep -A 20 namespace

# After editing rules, reassign so existing chunks pick up the new
# namespace. (`--force` re-embeds but keeps each file's stored namespace;
# `--reassign-namespaces` is what applies edited rules, and implies --force.)
mm index ~/.claude/projects --reassign-namespaces

# Inspect namespace distribution — open the Web UI Sources view:
#   http://localhost:8080/#sources    (colon prefixes group into collapsible
#                                      sections). There is no dedicated CLI
#   listing for rule-derived namespaces; the search below shows the label.
```

Search results surface the namespace label, so you can confirm a rule
fired:

```bash
mm search "your query"
# → "[claude:memory] …"
```

## Policy

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_POLICY__ENABLED` | `false` | Enable the background policy scheduler |
| `MEMTOMEM_POLICY__SCHEDULER_INTERVAL_MINUTES` | `60.0` | Minutes between policy runs |
| `MEMTOMEM_POLICY__MAX_ACTIONS_PER_RUN` | `100` | Cumulative action cap per scheduled run (checked between policies) |

When enabled, all policies created via `mem_policy_add` are executed periodically. Policies can always be run on demand via `mem_policy_run` regardless of this setting. The action count semantics vary by policy type (e.g. archived chunks vs consolidated groups). Each applied run is recorded with `source=scheduler`, so scheduled runs can be audited after the fact via `mem_policy_list(runs=N)` — see [automation](reference/automation.md).

### Policy type config keys

Each policy has a `config` JSON dict passed to `mem_policy_add`. The keys
depend on `policy_type`:

**`auto_archive`**

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `max_age_days` | int | `30` | Chunks older than this are archived |
| `archive_namespace` | str | `"archive"` | Destination namespace |
| `age_field` | str | `"created_at"` | `"created_at"` or `"last_accessed_at"` |
| `min_access_count` | int\|null | null | Only archive if `access_count ≤` this |
| `max_importance_score` | float\|null | null | Only archive if `importance_score <` this |
| `archive_namespace_template` | str\|null | null | Per-chunk expansion, e.g. `"archive:{first_tag}"` |

**`auto_promote`** (inverse of auto_archive)

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `source_prefix` | str | `"archive"` | Namespace prefix to search for candidates |
| `target_namespace` | str | `"default"` | Destination namespace for promoted chunks |
| `min_access_count` | int | `3` | Minimum access count to qualify |
| `min_importance_score` | float\|null | null | Minimum importance score (AND with access count) |
| `recency_days` | int\|null | null | Only promote if accessed within this many days |

**`auto_expire`** (deletes; preview with a dry run first)

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `max_age_days` | int | `90` | Delete chunks created longer ago than this that were never accessed (`access_count = 0`) |

**`auto_consolidate`**

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `min_group_size` | int | `3` | Minimum chunks per source to trigger consolidation |
| `max_groups` | int | `10` | Maximum source groups to process per run |
| `max_bullets` | int | `20` | Maximum bullet points in heuristic summary |
| `keep_originals` | bool | `true` | Keep original chunks after consolidation (recommended) |
| `summary_namespace` | str | `"archive:summary"` | Namespace for generated summary chunks |

**`auto_tag`**

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `max_tags` | int | `5` | Maximum tags added to each untagged chunk; chunks that already have tags are left alone |

## Webhook

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_WEBHOOK__ENABLED` | `false` | Enable webhook notifications |
| `MEMTOMEM_WEBHOOK__URL` | _(empty)_ | HTTP(S) endpoint to receive POST requests |
| `MEMTOMEM_WEBHOOK__EVENTS` | `["add", "delete", "search"]` | Event types to fire (currently emitted: `add`, `search`, `ask`) |
| `MEMTOMEM_WEBHOOK__SECRET` | _(empty)_ | HMAC-SHA256 signing key — when set, each request includes `X-Webhook-Signature: sha256=<hex>` |
| `MEMTOMEM_WEBHOOK__TIMEOUT_SECONDS` | `10.0` | HTTP request timeout per attempt |
| `MEMTOMEM_WEBHOOK__ALLOW_PRIVATE_HOSTS` | `false` | Deliver to a receiver on this machine or LAN (`localhost`, `192.168.…`). Off, the host must resolve to a public address |
| `MEMTOMEM_WEBHOOK__PROXY` | _(empty)_ | Explicit forward proxy (`http://` or `https://`). Webhooks never use an ambient `HTTP(S)_PROXY` |

Webhooks fire asynchronously with up to 3 retries on failure. The URL must be `http` or `https`.

Delivery goes direct and is checked where the socket opens: the host is resolved, every address in
the answer is classified, and a private, loopback, link-local or reserved address — including one
behind a public hostname — refuses the event (one warning, no retry). A literal such as
`http://127.0.0.1/` is refused at startup instead, with webhooks disabled. For a receiver on your
own machine or LAN set `allow_private_hosts`; for a network that requires a proxy set `proxy` — the
proxy then connects to the receiver, so the address policy is the proxy's to enforce.

### Minimal working example

```bash
export MEMTOMEM_WEBHOOK__ENABLED=true
export MEMTOMEM_WEBHOOK__URL=https://example.com/hooks/memtomem
export MEMTOMEM_WEBHOOK__SECRET=my-signing-key
```

The webhook body is JSON:

```json
{
  "event": "add",
  "data": {
    "file": "/path/to/memory.md",
    "chunks_indexed": 1
  }
}
```

To verify the signature in your handler:

```python
import hashlib, hmac

expected = hmac.new(
    b"my-signing-key", request.body, hashlib.sha256
).hexdigest()
assert request.headers["X-Webhook-Signature"] == f"sha256={expected}"
```

## Consolidation Schedule

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_CONSOLIDATION_SCHEDULE__ENABLED` | `false` | Enable periodic auto-consolidation |
| `MEMTOMEM_CONSOLIDATION_SCHEDULE__INTERVAL_HOURS` | `24.0` | Hours between consolidation runs |
| `MEMTOMEM_CONSOLIDATION_SCHEDULE__MIN_GROUP_SIZE` | `3` | Minimum chunks per source to trigger consolidation |
| `MEMTOMEM_CONSOLIDATION_SCHEDULE__MAX_GROUPS` | `10` | Maximum source groups to process per run |

## Warmup

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_WARMUP__ENABLED` | `false` | Pre-load local embedder/reranker models at MCP server start |

By default the embedding and reranker models load lazily on first use, so
the first query after server start pays the model download/load cost. With
warmup enabled the server front-loads that in a background task right after
startup. Note this is the one opt-in exception to the lazy-handshake
behaviour: an enabled warmup opens storage and loads models even for
sessions that never issue a tool call. Remote providers (ollama, openai,
cohere) are skipped — they have no local model to preload. CLI users can
run the same preload once with `mm warmup` (no flag needed).

## Health Watchdog

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_HEALTH_WATCHDOG__ENABLED` | `false` | Enable periodic health monitoring |
| `MEMTOMEM_HEALTH_WATCHDOG__HEARTBEAT_INTERVAL_SECONDS` | `60.0` | Lightweight heartbeat check frequency |
| `MEMTOMEM_HEALTH_WATCHDOG__DIAGNOSTIC_INTERVAL_SECONDS` | `300.0` | Diagnostic check frequency |
| `MEMTOMEM_HEALTH_WATCHDOG__DEEP_INTERVAL_SECONDS` | `3600.0` | Deep/expensive check frequency |
| `MEMTOMEM_HEALTH_WATCHDOG__MAX_SNAPSHOTS` | `1000` | Maximum historical health snapshots to retain |
| `MEMTOMEM_HEALTH_WATCHDOG__ORPHAN_CLEANUP_THRESHOLD` | `10` | Missing sources before automatic holding outside search triggers; no chunks are deleted |
| `MEMTOMEM_HEALTH_WATCHDOG__AUTO_MAINTENANCE` | `true` | Perform auto-maintenance actions on critical alerts |

The watchdog runs three tiers of checks at different intervals. Use `mem_watchdog` (or `mem_do(action="watchdog")`) to query health status on demand.

## Scheduler

Cron scheduler for memory-lifecycle jobs — compaction, importance decay,
dead-link cleanup, and dedup scans (see
[`mm schedule`](reference/automation.md#9-scheduled-jobs--mm-schedule-schedule_)). Both
`scheduler.enabled` **and** `health_watchdog.enabled` must be true for
schedules to fire: the dispatcher rides the watchdog loop, so the watchdog
gate wins.

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_SCHEDULER__ENABLED` | `false` | Master switch for cron-driven scheduled jobs (also gated by `health_watchdog.enabled`) |
| `MEMTOMEM_SCHEDULER__MAX_CONCURRENT_JOBS` | `1` | Maximum scheduled jobs running at once (must be ≥ 1) |
| `MEMTOMEM_SCHEDULER__DEFAULT_TIMEZONE` | `utc` | Schedule timezone. Phase A honors only `utc`; other values warn at startup and fall back to UTC |
| `MEMTOMEM_SCHEDULER__RUNNER_TIMEOUT_SECONDS` | `300.0` | Per-job wall-clock timeout in seconds (must be > 0) |

## LLM

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_LLM__ENABLED` | `false` | Enable LLM provider (required for LLM-powered features) |
| `MEMTOMEM_LLM__PROVIDER` | `ollama` | `ollama` (local), `openai` (cloud/compatible), or `anthropic` (cloud). A cloud provider receives note text, see [What leaves your machine](#what-leaves-your-machine) |
| `MEMTOMEM_LLM__MODEL` | _(empty)_ | Model name (empty uses provider default: ollama→gemma4:e2b, openai→gpt-4.1-mini, anthropic→claude-haiku-4-5-20251001) |
| `MEMTOMEM_LLM__BASE_URL` | `http://localhost:11434` | API endpoint URL |
| `MEMTOMEM_LLM__API_KEY` | _(empty)_ | API key (required for OpenAI/Anthropic/OpenRouter) |
| `MEMTOMEM_LLM__MAX_TOKENS` | `1024` | Maximum response tokens |
| `MEMTOMEM_LLM__TIMEOUT` | `60.0` | Request timeout in seconds |

The `openai` provider works with any OpenAI-compatible endpoint (LM Studio, vLLM, OpenRouter, etc.) — set `MEMTOMEM_LLM__BASE_URL` to the server's address. See [LLM Providers](llm-providers.md) for setup examples.

## Session Summary

> **Experimental** — the auto-summary is LLM-written, so its content and
> format can change without a deprecation window. An explicit `summary=` is
> supported. See [Stability](../../README.md#stability).

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_SESSION_SUMMARY__AUTO` | `true` | When `mem_session_end` is called without `summary=`, run an LLM auto-summary over chunks the session recorded as written |
| `MEMTOMEM_SESSION_SUMMARY__MIN_CHUNKS` | `5` | Minimum recorded write chunks before auto-summary fires |
| `MEMTOMEM_SESSION_SUMMARY__MAX_SUMMARY_TOKENS` | `500` | Output cap for the generated summary |
| `MEMTOMEM_SESSION_SUMMARY__MAX_INPUT_CHARS` | `60000` | Skip auto-summary when the assembled chunk body exceeds this; pass an explicit `summary=` instead |
| `MEMTOMEM_SESSION_SUMMARY__MAX_SUMMARY_LINKS` | `50` | Cap on `chunk_links` rows (`link_type="summarizes"`) written from the summary chunk back to the source chunks. Newest first, tail dropped. |
| `MEMTOMEM_SESSION_SUMMARY__EXPANSION_LOOKUP_TOP_K` | `3` | Rescue leg: top-K session-summary chunks examined to find source files to re-retrieve |
| `MEMTOMEM_SESSION_SUMMARY__EXPANSION_SCORE_THRESHOLD` | `0.3` | Minimum summary-chunk score before its summarized source files are pulled into the rescue leg |
| `MEMTOMEM_SESSION_SUMMARY__EXPANSION_RESCUE_WEIGHT` | `0.5` | RRF weight applied to the rescue-leg result list (past-session source chunks) |

Requires `MEMTOMEM_LLM__ENABLED=true` and a configured provider. MCP sessions use their marked write-event chunk IDs, so writes scattered by namespace rules are included while unrelated chunks from the same namespace and time window are not. Sessions created by legacy, CLI, or LangGraph paths, and sessions marked with incomplete provenance, retain the namespace/time-window fallback. Generated summaries are persisted as `archive:session:<id>` chunks (hidden from default `mem_search`). Skip reasons (`disabled`, `no llm`, `below min_chunks`, `too large`, `empty output`, `llm error`) surface in the `mem_session_end` response so operators can see why auto-summary did not fire.

Each ended session also records *where* its summary came from:
`summary_provenance` on the session row is `exact` (built from the
write-provenance chunk set selected by recorded id), `fallback` (the
namespace/time-window scan was used instead), or `manual` (supplied by the
caller — `mm session end` with `--summary` or `--auto`, `mm session wrap`, or
the LangGraph adapter). Absence means unknown (a legacy row, or a session that ended with no
summary) and carries no claim either way. A separate boolean,
`provenance_incomplete`, flags sessions whose write tracking is known to be
partial. The dev-mode web Sessions panel renders these as summary-origin
badges — *recorded* (exact), *inferred* (fallback), *provided* (manual), plus
*incomplete*.

In dev mode, `GET /api/sessions/{id}/entities` lists the distinct entity
types and values currently indexed for visible chunks the session wrote.
For example, a complete response can contain
`{"session_id":"s1","status":"complete","reason":null,"entities":[{"entity_type":"person","entity_value":"Alice"}]}`.
A tracked session that ended with no writes returns `"entities":[]`. Deleting or
re-indexing a written chunk can remove its entities from later responses.

An active session returns `"status":"incomplete"`, `"reason":"session_active"`,
and `"entities":null` because writes can still be recording their events.
If entity backfill is unfinished or stale, or an ended session lacks complete
write provenance, the response has `"status":"incomplete"`, a reason, and
`"entities":null`. An unknown session returns HTTP 404. This query works
independently of automatic summaries and the LLM provider.

## Session Trace

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_SESSION_TRACE__ENABLED` | `false` | Enable session CLI command execution tracing. |
| `MEMTOMEM_SESSION_TRACE__JSONL_ENABLED` | `true` | Enable JSONL tracing output. |
| `MEMTOMEM_SESSION_TRACE__JSONL_PATH` | `~/.memtomem/traces/session-traces.jsonl` | File path where JSONL session traces are stored. |
| `MEMTOMEM_SESSION_TRACE__LANGFUSE_ENABLED` | `false` | Enable Langfuse integration for tracing session CLI commands (requires the `langfuse` package). |
| `MEMTOMEM_SESSION_TRACE__LANGFUSE_PUBLIC_KEY` | _(empty)_ | Public key for your Langfuse project. |
| `MEMTOMEM_SESSION_TRACE__LANGFUSE_SECRET_KEY` | _(empty)_ | Secret key for your Langfuse project. |
| `MEMTOMEM_SESSION_TRACE__LANGFUSE_HOST` | _(empty)_ | Langfuse host URL (e.g. `https://cloud.langfuse.com` or self-hosted endpoint). |
| `MEMTOMEM_SESSION_TRACE__SAMPLING_RATE` | `1.0` | Sampling rate for Langfuse spans, from `0.0` (no spans) to `1.0` (send all). Note: local JSONL logging is not affected by sampling (disable output via `MEMTOMEM_SESSION_TRACE__ENABLED=false` or `MEMTOMEM_SESSION_TRACE__JSONL_ENABLED=false`). |
| `MEMTOMEM_SESSION_TRACE__PAYLOAD_MODE` | `metadata` | Payload logging mode: `metadata` (no payloads logged / None), `redacted` (replaces secret-looking fields like passwords/keys with `***` while leaving ordinary values intact), or `full` (log complete input/output). |
| `MEMTOMEM_SESSION_TRACE__MAX_PAYLOAD_CHARS` | `10000` | Maximum character length for payload properties before truncation. |

When `MEMTOMEM_SESSION_TRACE__LANGFUSE_ENABLED=true` is set, both public and secret keys must be supplied, and the `langfuse` Python package must be installed (e.g., via `pip install 'memtomem[langfuse]'` or `uv tool install 'memtomem[all]'` which includes it).

Supply the keys in the settings above or use the Langfuse SDK’s environment variables, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and optionally `LANGFUSE_HOST`. The SDK reads these values directly. memtomem never copies them into its configuration.

To enable tracing, set `MEMTOMEM_SESSION_TRACE__LANGFUSE_ENABLED=true` or enable it in `config.json`. Setting `LANGFUSE_ENABLED` alone has no effect.

## Tool Mode

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_TOOL_MODE` | `core` | Which MCP names are exposed: `core` (9), `standard` (39 incl. `mem_do`), `full` (98 tools) |
| `MEMTOMEM_EXTRA_TOOLS` | *(unset)* | Comma-separated registered tool names exposed individually on top of the mode (no effect in `full`). List the tools a skill needs so its allowlist can name them individually without granting `mem_do`. Bundled plugins and registrations created by `mm init --mcp` include `mem_update_coverage` for `harvest` outside `topic` mode. Add it to manual registrations and to entries created by `mm init` in memtomem 0.7.2 or earlier. If you also set it in the environment your MCP client inherits, use the same combined list (your names plus `mem_update_coverage`) in both places, or unset the inherited one and keep the combined list in the entry. This setting controls which registered tools appear. It does not grant access. The server logs and ignores unknown names. |

In `core` mode, use `mem_do(action="...", params={...})` to access any non-core action; `mem_do(action="help")` lists them. Fewer tools means less context usage for AI agents.

## Web UI Mode

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_WEB__MODE` | `prod` | `prod` shows the standard dashboard. Use `dev` to include maintainer pages |
| `MEMTOMEM_WEB__HOST` | `127.0.0.1` | Bind address for the `memtomem-web` entry point (overridden by its `--host`). `mm web` does not read it; pass `mm web --host` |
| `MEMTOMEM_WEB__PORT` | `8080` | Bind port for the `memtomem-web` entry point (overridden by its `--port`). `mm web` does not read it; pass `mm web --port` |
| `MEMTOMEM_WEB__CSRF_ENFORCE` | `true` | CSRF protection for the Web UI's mutating endpoints; set `0`/`false`/`no` only for emergency rollback |

`mm web --mode {prod,dev}` overrides the env. `mm web --dev` is a shortcut for `--mode dev` and is mutually exclusive with `--mode`. An invalid value fails fast rather than silently falling back.

Tab classification changes over time — run `mm web --dev` to see the full surface of your installed version. Dev-only API endpoints (for example `/api/sessions`, `/api/scratch`, `POST /api/namespaces/{ns}/rename`, `DELETE /api/namespaces/{ns}`) return 404 in `prod` mode; switch to `dev` mode if you're scripting against them. The namespace list (`GET /api/namespaces`) and cosmetic metadata edit (`PATCH /api/namespaces/{ns}`) are prod-tier and respond in both modes — see ADR-0007.

## Context Gateway

Settings for the multi-project context UI (Skills, Custom Commands, and
Subagents) that ships with `mm web`. The discovery surface enumerates every
project root the gateway knows about — the server's current working
directory, any roots registered via the Web UI, and (opt-in) decoded paths
from `~/.claude/projects/`. These project roots populate `project_shared`
and `project_local` tier entries; the `user` tier (per ADR-0011 §1) is a
separate, always-visible axis whose canonical lives under
`~/.memtomem/<artifact>/`.

> For a task-first walkthrough of the Store → Push → Runtime model, see the
> [Context Gateway](context-gateway.md) guide. This section is the
> environment-variable reference.

When an artifact row is `Not yet pulled`, the Web Context Gateway shows a
scope-aware remediation block. `project_shared` can be bootstrapped with the
web Pull action or with `mm context init --include=agents,commands,skills
--scope project_shared --confirm-project-shared` followed by `mm context sync
--include=agents,commands,skills --scope project_shared`. The `user` tier is
read-only in the Web UI, so use the matching `--scope user` CLI flow. The
`project_local` tier is a gitignored draft tier; use `--scope project_local`
to seed drafts, and expect push to report the no-runtime-fan-out skip.

All writes into the git-tracked `.memtomem/` tree — push fan-out, `mm context
install`/`update` from the wiki, version create, and the web hook-rule
promote — pass the ADR-0011 §5 privacy gate first: a detected secret
hard-refuses the write with no bypass flag, because git history cannot be
retracted.

For multi-device sync, treat project-shared Context Gateway files as part of
the project repo: commit `<project>/.memtomem/context.md`,
`<project>/.memtomem/{agents,skills,commands}/`, and
`<project>/.memtomem/settings.json` when you want them shared. Do not sync
`~/.memtomem/known_projects.json`; it is the Web UI's per-machine Add Project
registry and stores local absolute paths.

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_CONTEXT_GATEWAY__KNOWN_PROJECTS_PATH` | `~/.memtomem/known_projects.json` | Where the Web UI persists "Add Project" registrations. The Sources, Skills, Custom Commands, and Subagents tabs render one collapsible group per registered project root. |
| `MEMTOMEM_CONTEXT_GATEWAY__EXPERIMENTAL_CLAUDE_PROJECTS_SCAN` | `false` | [Experimental](../../README.md#stability). When `true`, the gateway also reverse-decodes `~/.claude/projects/<encoded>` directory names into project roots and surfaces them as discovered roots. Off by default — the encoding is fragile around dash-containing paths, so this stays gated behind explicit consent. |
| `MEMTOMEM_CONTEXT_GATEWAY__AUTO_DISPLAY_CONFIGURED_PROJECTS` | `true` | Auto-surface `~/.claude/projects/` scan candidates that already carry a runtime marker, without an explicit Add Project step |

## Hooks

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_HOOKS__TARGET_SCOPE` | `user` | Tier that `mm context` writes memtomem-managed Claude Code hook rules into: `user` (`~/.claude/settings.json`), `project_shared` (`<project>/.claude/settings.json`), or `project_local` (`<project>/.claude/settings.local.json`). See ADR-0010 §3. |

## Maintenance

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_MAINTENANCE__EXPERIMENTAL_DUPLICATE_BRIEF` | `false` | [Experimental](../../README.md#stability). When `true`, `mem_dedup_scan` shows the following details for each member of a candidate pair — heading, namespace, scope, tags, validity window, the stored read-only flag, where it sits in its source, and its relations and links. One more line names the fields the two members differ on. Use these details to assess the pair. The scan makes no recommendation, changes no data, and selects and orders pairs as before. Each member is shown as the store holds it when the brief is written, which is a second read after the scan: a heading or line number that changed in between shows its new value, and a near pair keeps the score the scan computed. The final line counts omitted pairs. A pair is omitted if either member is missing on the second read or if the bodies of an exact pair no longer match. A member may have been deleted or hidden because its source is on hold or awaiting a check. The same rule applies to policy summaries whose parent source is in either state. Stored values (headings, tags, namespaces, scopes, paths, the preview) are printed in double quotes with quotes, backslashes and non-printable characters escaped; in the preview a line feed is shown as a space, as the plain scan shows it. A validity bound is printed to the second in UTC, or as `unix <seconds>` when it lies outside the years 1 to 9999. Output is about three times as long per pair. Set it in `config.json` (`{"maintenance": {"experimental_duplicate_brief": true}}`) or with this variable; `mm config set` and `mem_config` do not change it |

## Memory

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_MEMORY__AUTHOR` | (empty) | The name in the `author:<name>` tag of the entries you write to a repository that keeps [one file per shared memory](team-shared-memory.md). Empty uses `git config user.name` in that repository. A running server uses a changed Git name within a minute. It is written as one line of at most 64 characters: control characters are removed and commas become spaces. A name that contains an email address is not used. Other writes carry no author tag. Set it in `config.json` (`{"memory": {"author": "Jay"}}`) or with this variable; `mm config set` and `mem_config` do not change it |

## Advanced / operator environment variables

These are read directly from the process environment (not the layered
`config.json` / `config.d/` sources) and are rarely changed. They still
carry the `MEMTOMEM_` prefix.

| Variable | Default | Description |
|----------|---------|-------------|
| `MEMTOMEM_LOG_LEVEL` | `INFO` | `memtomem-server` and `mm web` log level (`DEBUG`, `INFO`, `WARNING`, ...). In `mm web`, `DEBUG` adds one `web.request` line per `/api` request |
| `MEMTOMEM_LOG_FORMAT` | `text` | `memtomem-server` and `mm web` log format: `text` or `json` |
| `MEMTOMEM_WIKI_PATH` | `~/.memtomem-wiki` | Override the wiki store location (ADR-0008) |
| `MEMTOMEM_FASTEMBED_CACHE` | `~/.memtomem/cache/fastembed` | Select ONNX / `fastembed` model snapshot storage (also selectable with `FASTEMBED_CACHE_PATH`). Xet cache data stays at `HF_XET_CACHE` (default `HF_HOME/xet/`), with logs normally in its `logs/` directory; memtomem preserves Hugging Face defaults. See [Embeddings](embeddings.md#onnx-local-no-server) for log-only relocation. |
| `MEMTOMEM_INDEX_DEBOUNCE_QUEUE` | `~/.memtomem/index_debounce_queue.json` | Test-only override of the file-watcher debounce queue file path; not meant for normal use |

## Querying and Modifying at Runtime

You can also inspect and change settings at runtime via the `mem_config` MCP tool. It is exposed as an
individual tool only under `MEMTOMEM_TOOL_MODE=full`; in `core` or `standard` mode call
`mem_do(action="config", params={...})`, or use the `mm config` CLI / the Web UI Settings tab:

```
mem_config()                                      # Output all settings as JSON
mem_config(key="search.default_top_k")            # Query a single value
mem_config(key="search.default_top_k", value="20")  # Change for this server process
mem_config(key="search.default_top_k", value="20", persist=True)  # Persist to config.json
```

`mem_config` reads `session_trace.*` but does not change it, and its `persist=True` saves do not
change what the `session_trace` section of `config.json` sets: whether session traces are
recorded, and where they go, is set with `mm config set session_trace.<field> <value>`.

### CPU ONNX profiles

New ONNX configurations default to `multilingual-e5-small` (384 dimensions,
512 input tokens). Explicit existing models, including `bge-m3`, stay selected.
E5 uses mean pooling, L2 normalization, `query: ` for queries and `passage: `
for documents. Its pinned tokenizer counts the complete rendered input;
embedding an oversized passage fails instead of silently truncating it, while
oversized query-side input, such as a search query, is truncated with a warning.
The E5 defaults are 384 body tokens, 96 description tokens, soft target 320,
minimum 96, overlap 0, two inference threads, batch four, and CPU arena off.
Changing from BGE-M3 requires a separate 384-dimensional index and reindexing.

`embeddinggemma-2` is an opt-in alternative (768 dimensions, `fp32` only). It is
also loaded from a pinned, checksummed revision. Queries get the prefix
`task: search result | query: ` and documents `title: none | text: `. Input over
`max_sequence_tokens` is truncated with a warning.

`memtomem-embed-small` is opt-in too (384 dimensions, 512 input tokens). It
takes the E5 chunk budget and prefixes above, counted with its own tokenizer,
and refuses an oversized passage the same way. It keeps the default four
inference threads and always embeds one text per run. Its files are loaded from a
pinned, checksummed revision, or from `onnx_artifact_path` when it is set, with
`onnx_variant` left at its default; see [Embeddings](embeddings.md#onnx-local-no-server).

ONNX model names are matched without regard to case, and a short alias and its
full id (`multilingual-e5-small` and `intfloat/multilingual-e5-small`, `bge-m3`
and `BAAI/bge-m3`) name one model. Changing only the spelling therefore keeps
the same profile, dimension and pinned snapshot, and is not a model switch.
`memtomem-embed-small` has only its short name; its Hugging Face repository id is
not accepted as a model name.
Ollama and OpenAI model names are still compared exactly, because those
providers receive them as written.

| Environment variable | Default | Meaning |
|---|---|---|
| `MEMTOMEM_EMBEDDING__ONNX_VARIANT` | `fp32` | `fp32`, `int8-arm64`, `int8-avx2`, `int8-avx512`, or `int8-avx512-vnni`; the quantized variants are accepted for E5-small and BGE-M3 only; restart and explicit index migration required when changed |
| `MEMTOMEM_EMBEDDING__ONNX_ARTIFACT_PATH` | empty | Local exported quantized artifact directory with checksummed `manifest.json`; no automatic fallback. For `memtomem-embed-small`, the directory with its `model.onnx` and `tokenizer.json`, without a manifest |
| `MEMTOMEM_INDEXING__CHUNK_INPUT_PREFIX` | empty; E5 and `memtomem-embed-small` `passage: ` | Exact model-role prefix included in final input token accounting; restart required |
| `MEMTOMEM_INDEXING__INDEX_MASKING_MANIFEST_PATH` | empty (disabled) | Owner-only reviewed masking manifest for exact source paths, content SHA-256, and complete-block line spans. Changed sources or invalid manifests use the normal privacy guard; masked chunks are read-only. Does not enable automatic masking. |
| `MEMTOMEM_INDEXING__WATCHER_DEBOUNCE_MS` | `5000` | Quiet period before automatic reindexing, 1–30000 ms |
| `MEMTOMEM_INDEXING__WATCHER_MAX_WAIT_MS` | `30000` | Maximum event collection window, 1–30000 ms, even under continuous edits |

The watcher coalesces paths and retries transient failures with bounded jitter.
An edit still waiting for a retry when the server stops is recorded in the store
and tried again at the next start, also with `startup_backfill` off, if the file
is then still in a watched directory and of a supported type.
An unchanged completed source can reuse a transactionally recorded receipt
under the existing per-source lock, after privacy checks. Forced indexing,
namespace reassignment, enrichment and automatic summarization use the normal
indexing path. Receipts check current chunk/index completeness and policy;
they are not a substitute for backup or database integrity checks. A receipt
is tied to the memtomem release and its installed source files, read when the
indexer loads. After an upgrade, or a code change in a source checkout, the
first index run by the new code re-chunks each unchanged source once; chunks
whose text and context still match keep their vectors. A server or watcher
already running keeps the code it started with until it is restarted. The
watcher window bounds scheduling; inference and lock contention can add execution time.
See `tools/cpu-embedding/` for pinned INT8 export and isolated measurements.
