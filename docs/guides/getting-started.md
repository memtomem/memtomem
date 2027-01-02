# Getting Started

This guide takes a new installation from zero to one verified memory round
trip. You do not need an existing notes directory, embedding server, API key,
or connected AI editor for the first success.

**On this page**

- [Quickstart](#quickstart)
- [What is memtomem?](#what-is-memtomem)
- [Prerequisites](#prerequisites)
- [Install](#install)
- [Setup without questions](#setup-without-questions)
- [Setup wizard](#setup-wizard)
- [First use](#first-use)
- [Connect to your AI editor](#connect-to-your-ai-editor-manual)
- [Sync memories across your own machines](#optional-sync-memories-across-your-own-machines)
- [Troubleshooting](#troubleshooting)
- [Next steps](#next-steps)

## Quickstart

```bash
uv tool install --python 3.12 'memtomem[all]'
mm init
mm status
mm add "Deployment checklist uses blue-green rollout" --tags ops
mm search "blue-green"
```

`--python 3.12` needs a copy of Python 3.12 that uv can find or download (see
[Prerequisites](#prerequisites)). If uv cannot download Python, install
Python 3.12 first, or specify your installed version. For example, run
`uv tool install --python 3.13 'memtomem[all]'` with your version in place of
`3.13`.

The last command should return the sentence you just added. `mm add` creates a
Markdown file under your configured user memory directory and indexes it
immediately, so this flow does not depend on a pre-existing `~/notes` folder.

If setup registered an MCP client, ask that client to `Call the mem_status
tool` after the terminal round trip succeeds.

## What is memtomem?

memtomem gives AI coding agents long-term memory backed by files you control.
It indexes Markdown, JSON, YAML, TOML, Python, and JavaScript/TypeScript
content and can search by keywords, meaning, or both.

Key terms:

- **MCP** (Model Context Protocol) — how an AI client calls memtomem tools.
- **Embedding** — a numeric representation used for meaning-based search.
- **`memtomem-server`** — the MCP server your AI client starts.
- **`mm`** — the terminal CLI for setup, memory work, and operations.

Core memory operations are hook-free by default: they run only when you or an
agent calls them. Optional client hooks are explicit integrations and can be
installed or removed separately.

## Prerequisites

<a id="pick-an-embedding-path-optional"></a>

| Requirement | Install | Verify |
|---|---|---|
| Python 3.12 | [python.org](https://python.org), or let uv download it | `uv python find --system 3.12` |
| Python 3.12+ (pipx only) | [python.org](https://python.org) | `python3 --version` |
| `uv` or `pipx` | [uv installation](https://docs.astral.sh/uv/getting-started/installation/) | `uv --version` |
| An AI editor | Optional for the terminal first success | — |

The `uv tool install` and `uvx` commands that specify `--python 3.12`
require a copy of Python 3.12 that uv can find or download. By default, uv
downloads it if needed.

If you have only a newer version and set `python-downloads = "never"` or
`"manual"`, uv reports `No interpreter found for Python 3.12`. When offline,
uv cannot download Python even if the packages are already cached.

Install Python 3.12 first (`uv python install 3.12` can download it with
`"manual"` but not with `"never"`), or change `3.12` in the install command
to the Python you have. For example, run
`uv tool install --python 3.13 'memtomem[all]==0.8.1'`).

The Quickstart installs the `all` extra so every documented path is available.
For the smallest installation, omit `[all]`: it searches by keyword (BM25)
until you configure an embedding provider, and Ollama or OpenAI need no
extra.

## Install

Choose one installation path. The remainder of this guide uses a global tool
install, where commands are invoked as `mm ...`.

### Option A: From PyPI (recommended for most users)

```bash
uv tool install --python 3.12 'memtomem[all]'   # or: pipx install 'memtomem[all]'
mm --version
```

Both `--python 3.12` installs in this section need a copy of Python 3.12 that uv can
find or download. If downloads are disabled, see [Prerequisites](#prerequisites).

`[all]` includes every bundle below. For an install without optional downloads
(keyword search until you configure Ollama or OpenAI):

```bash
uv tool install --python 3.12 memtomem
```

Add features later with a reinstall such as:

```bash
uv tool install --reinstall 'memtomem[onnx,web]'
```

`--reinstall` replaces the whole extra set, so list every extra you want to
keep: an `[onnx]` install reinstalled as `'memtomem[web]'` loses ONNX. A plain
`mm upgrade` keeps the extras it detects from the current install; an explicit
`mm upgrade --extras` list must also name the complete set.

<a id="optional-extras"></a>

#### Optional extras

| Extra | Adds |
|---|---|
| `onnx` | Local FastEmbed embeddings and reranking |
| `ollama` | Nothing — a compatibility name; the Ollama provider needs no extra |
| `openai` | Nothing — a compatibility name; the OpenAI provider needs no extra |
| `korean` | Kiwi Korean tokenizer |
| `code` | Tree-sitter AST chunking for Python, JS/TS, Go, Rust, Java, C/C++, C#, Kotlin, Swift, Ruby, and Bash |
| `web` | FastAPI/uvicorn Web UI runtime |
| `langfuse` | Langfuse tracing |
| `langgraph` | `MemtomemStore` and `MemtomemBaseStore` adapters |
| `collections` | OS credential storage for live Slack and Notion search |
| `all` | Every extra above |

The `ollama` and `openai` extras are the two exceptions to the "extra unlocks a
feature" rule: both providers call their HTTP APIs directly through `httpx`, a
base dependency, so **the Ollama and OpenAI providers work without installing
either extra**. The two extras install nothing; the names are kept so existing
install commands that list them keep working without an unknown-extra warning.
memtomem never imports the official SDKs, so code of your own that uses them
must depend on them directly.

### Option B: Project dependency (per-project isolation)

```bash
uv add 'memtomem[all]'
uv run mm init
```

Use the `uv run` prefix for every command in this installation mode.

### Option C: From source (for development or testing)

```bash
git clone https://github.com/memtomem/memtomem.git
cd memtomem
uv sync
uv run mm --help
```

Source checkouts also use the `uv run mm ...` form.

## Setup without questions

```bash
mm setup
```

`mm setup` creates the store with the wizard's defaults, indexes the Claude Code and
Codex memory files it finds (or writes one first note), connects the coding agents
installed on this machine, and ends with a real search. It exits 1 when that search
finds nothing. Run it again whenever you install another agent: an existing store
keeps its settings, and an agent that already has memtomem is left alone.

| Agent | How `mm setup` connects it |
|---|---|
| Claude Code, Codex CLI, Antigravity CLI | Installs the memtomem plugin with the agent's own command. If that fails, it registers the plugin's server without the workflow skills |
| Hermes Agent | Installs the memtomem plugin from the Hermes catalog |
| OpenClaw | `openclaw mcp set memtomem` |
| Cursor, OpenCode, Kimi Code | Adds one `memtomem` entry to the agent's MCP file |

Before it edits an MCP file (Cursor, OpenCode, Kimi Code), it copies the file beside itself
as `<name>.mm-backup-<time>`. `mm setup --undo` removes the `memtomem` entry from those
files, unless you changed the entry since. For the other agents it prints the command to
run, for example `claude plugin uninstall memtomem@memtomem`. It keeps your memories and
settings, and the copies. `--preset minimal` skips the model download, and `--no-agents` leaves every
agent alone.

When the model for semantic search cannot be downloaded, `mm setup` and `mm init` say
so, set up keyword search, and print the commands that turn semantic search on later. For
`mm setup` with the notes directory in its default place they are:

```bash
mm init --non-interactive --preset english
mm embedding-reset --mode apply-current     # asks first; answer y
mm index --force ~/memories     # one line for each memory folder it found
```

Close your agents and `mm web` first, and run them once the model host (`huggingface.co`) can
be reached. If one fails, stop and start again from the first. `mm init` sets the database path
and the memory folders again, so if you changed those since, follow
[Switching models on an existing index](embeddings.md#switching-models-on-an-existing-index)
instead.

## Setup wizard

To choose the settings yourself, run:

```bash
mm init
```

The picker offers four paths:

<a id="choose-your-setup"></a>

| Preset | Search stack | Choose it when |
|---|---|---|
| **Minimal** | BM25 keyword search | You want no model download or external service |
| **English (Recommended)** | Local ONNX `multilingual-e5-small` embedding, no reranker | Most notes are English |
| **Korean-optimized** | Local ONNX `multilingual-e5-small` embedding + Korean tokenizer, no reranker | Notes include Korean, Chinese, or Japanese |
| **Advanced** | Full ten-step wizard | You need to choose every provider and path |

The agent plugins start memtomem without the Korean tokenizer. If you choose
**Korean-optimized** and also use a plugin, read
[Korean keyword search with agent plugins](korean-keyword-search.md) first.

No preset turns on a reranker: when one is on, a cross-encoder rescores the
candidates of a search that is not served from the result cache, which adds
noticeable time to it. The default model reads English only, so queries in Korean
or another non-Latin script skip it. To add one later, run
`mm config set rerank.enabled true`, or choose a model in the **Advanced**
wizard's reranker step.

To try keyword search, choose **Minimal**. It needs no model
download or external service. Run `mm init` again later to
switch to English, Korean-optimized, or Advanced settings.

Preset paths ask for the memory directory and optional MCP registration. The
result is stored in `~/.memtomem/config.json`; generated MCP entries contain
the server command, not duplicate environment overrides.

For automation:

```bash
mm init --non-interactive --preset minimal --mcp skip
mm init --non-interactive --preset english --mcp skip
mm init --non-interactive --preset korean --mcp skip
```

`mm init --advanced` runs the full ten-step wizard and is interactive; it is
not an automation entry point.

`-y` was a deprecated alias for `--non-interactive` through 0.4.x. Since
v0.5.0 it is accepted and ignored — it does not answer `mm init`'s prompts —
so scripts must pass `--non-interactive`. `mm init --advanced` and
`mm init --preset <name>` are interactive: without a terminal they refuse
rather than run their prompts against EOF.

## First use

### 1. Check the store

```bash
mm status
```

This confirms that the config and database can be opened. After `mm setup`, or
`mm init` with its defaults accepted, the store already holds your existing notes
or one first note. After `mm init --non-interactive`, or if you declined indexing,
it reports zero chunks.

### 2. Add one memory

<a id="3-add-a-memory"></a>

```bash
mm add "Deployment checklist uses blue-green rollout" --tags ops
```

The command writes the entry to the first configured user memory directory
and indexes it immediately.

### 3. Find it again

<a id="2-search"></a>

```bash
mm search "blue-green"
```

The result should contain the same sentence. For scripts, use `mm status
--json` and the documented JSON forms of write commands.

### 4. Index existing notes

<a id="1-index-your-notes"></a>

Once the controlled round trip works, point memtomem at a directory that
already exists:

```bash
mm index /path/to/your/notes
mm search "a phrase from those notes"
```

See [Core memory tools](reference/core-memory-tools.md) for incremental
indexing, filters, namespaces, redaction, and force-reindex behavior.

Indexing a writable memory directory leaves an empty
`.<name>.lock` file next to each indexed file. Those
are cross-process lock sidecars, they are meant to stay, and they belong in
your `.gitignore`. Indexing a read-only root or a path outside your memory
directories leaves the source directory untouched. See
[Configuration → Lock sidecars](configuration.md#lock-sidecars-namelock).

### 5. Organise memories with namespaces

Namespaces are optional labels such as `work`, `personal`, or a project name.
Use the default while learning; see [Configuration → Namespace](configuration.md#namespace)
when you need path-based rules or bulk organization.

## Connect to your AI editor (manual)

<a id="claude-code"></a>
<a id="cursor-windsurf-claude-desktop-antigravity-cli-gemini-cli"></a>
<a id="verify-connection"></a>

If the setup wizard registered your client, restart or reconnect it and ask:

```text
Call the mem_status tool
```

If you skipped registration, use the client-specific instructions in
[MCP Client Setup](mcp-clients.md). A normal manual registration starts the
server and lets it read `~/.memtomem/config.json`; it should not repeat
`MEMTOMEM_INDEXING__MEMORY_DIRS` in the MCP entry unless you intentionally
want an environment override.

Claude Code's minimal manual registration is:

```bash
claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- memtomem-server
```

`MEMTOMEM_EXTRA_TOOLS` is not a setting: it exposes `mem_update_coverage`,
which the plugins' `harvest` workflow needs outside `topic` mode (see
[Project workflows](project-workflows.md)).

This reuses the persistent `memtomem[all]` environment installed above. For a
one-off setup without a persistent install, use `uvx --python 3.12 --isolated
--from "memtomem[all]==0.8.1" memtomem-server`; like the install, it needs a copy of
Python 3.12 that uv can find or download ([Prerequisites](#prerequisites)).
Claude Code users can instead
install the [memtomem plugin](integrations/claude-code.md#mcp-server-setup),
which provides an exact-pinned MCP server and nine focused workflows. Automatic
indexing hooks are supplied only by the separate `memtomem-automation` plugin.
Manual and plugin-managed server copies are not run simultaneously.

## Optional: Sync memories across your own machines

The first-use flow indexes one local directory. To keep a private Markdown
memory repository synchronized across your machines, follow
[Multi-device sync](multi-device-sync.md). This is separate from database
export/import and from Context Gateway artifact push/pull.

## CLI reference

<a id="4-recall-recent-memories"></a>

Daily commands are intentionally small:

```bash
mm status
mm add "note" --tags tag1,tag2
mm index /path/to/notes
mm search "query"
mm recall --since 2026-01-01
```

Use `mm --help` for the installed command tree and
[Data, config & CLI](reference/data-config-cli.md#cli-reference) for the full
reference.

## Troubleshooting

### Indexed, but search returns nothing

Run `mm status`, confirm `total_chunks` is nonzero, remove filters, and search
for an exact phrase from a known file. Then see
[Operations → No results found](reference/operations.md#no-results-found).

### "Nothing gets indexed" — path outside your index roots

Use an existing path with `mm index /absolute/path`. If a managed write is
outside the configured roots, add it through `mm init`, the Web UI, or the
documented config surfaces before retrying.

A bare `mm index` with no path walks the current directory and says so on
stderr (`Indexing <dir> (no PATH given, so the current directory).`). Run
inside a code checkout, it pulls in tooling and fixture files, the redaction
gate refuses the ones that look like they carry secrets, and the command
exits 1, which can look like a broken install. Name your memory directory
instead.

### "Ollama not found" or "not running"

Run `ollama list`, pull the configured model, or switch to the Minimal/ONNX
path. See [Embeddings](embeddings.md#ollama-local-server).

### "Embedding dimension mismatch"

The configured embedding settings differ from the ones the store was built
with. If you meant to change them, follow
[Switching models](embeddings.md#switching-models-on-an-existing-index): the
steps there reset the vector index and re-embed your files. If you did not,
see [Reset Flow](configuration.md#reset-flow) for restoring the stored
settings.

### "No such command" when running `mm`

```bash
uv tool update-shell
uv tool install 'memtomem[all]' --refresh
```

Open a new shell after updating PATH. Project/source installs require
`uv run mm` instead.

### Tools don't appear in my editor

Confirm `mm status` works in a terminal, then restart the client and follow
[MCP Client Setup → Verifying Your Connection](mcp-clients.md#10-verifying-your-connection).

### Install and upgrade issues

To upgrade a `uv tool` install, run `mm upgrade` (or
`mm upgrade --version <X.Y.Z>` for an exact release) rather than re-running
`uv tool install`; the [CLI reference](reference/data-config-cli.md#cli-reference)
covers what it preserves and stops. If `mm --version` is still older
than the latest release right after installing, re-run the installation
command with `--refresh`. pipx, project, and source installs use their own
package-manager workflow. Detailed recovery commands live in
[Data, config & CLI](reference/data-config-cli.md#cli-reference).

Releases after 0.8.1 migrate the database to schema version 5 the first time
they open it, and older releases cannot open it afterwards: an older `mm`, or a
server an MCP entry pins to an older version, stops with `only supports up to 3`.
Upgrade every copy to the same release. If the upgrade reports that running
memtomem processes have the store open under the older schema, stop the
processes it names and retry. See
[Schema version errors after an upgrade](reference/operations.md#schema-version-errors-after-an-upgrade).

## Optional: Share rules, skills, sub-agents, and commands across editors

The [Context Gateway](context-gateway.md) keeps canonical artifacts in a
project or user Store and syncs them to supported runtimes. Its Wiki is a
separate, optional upstream library—not the Store itself.

## Optional: STM Proxy — Proactive Memory Surfacing

[memtomem-stm](https://github.com/memtomem/memtomem-stm) is a separate MCP
proxy for automatic surfacing, compression, and caching. memtomem core remains
the long-term-memory store and works without STM.

## Optional: Web UI

```bash
mm web
```

Open `http://127.0.0.1:8080`. Use `mm web --dev` only when you need maintainer
pages. See [Operations → Web UI](reference/operations.md#web-ui) before any
off-loopback exposure.

## Optional: LLM Provider

Basic indexing and search do not require an LLM. Configure one only for
features such as query expansion, extraction, auto-tagging, and richer
summaries. See [LLM Providers](llm-providers.md).

## Uninstall

Use `mm uninstall` for guided removal. The dedicated
[Uninstalling memtomem](uninstall.md) guide explains how to preserve the
database or remove client registrations and project artifacts.

## Next steps

- [Coding-agent sample](../../examples/onboarding/retry-policy/README.md) — recover a decision and its ADR source.
- [Model-free LangGraph notebooks](../../examples/notebooks/README.md) — three self-contained Korean labs, without API keys.
- [Claude Code & Codex CLI plugin quickstart](plugin-quickstart.md) — save and find your first memory through the plugin instead of the CLI.
- [한국어 바이브코딩 빠른 시작](vibe-coding-getting-started-ko.md) — Claude Code·Codex CLI 플러그인으로 첫 기억을 저장·검색하세요.
- [MCP Client Setup](mcp-clients.md) — connect an editor.
- [Core memory tools](reference/core-memory-tools.md) — index and search real data.
- [Embeddings](embeddings.md) — improve semantic search quality.
- [Context Gateway](context-gateway.md) — push agent artifacts.
- [Operations & troubleshooting](reference/operations.md) — diagnose and audit.
