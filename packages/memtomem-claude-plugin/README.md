# memtomem — Claude Code Plugin

Project memory for Claude Code, backed by the memtomem Markdown-first memory MCP
server: `/memtomem:handoff` saves a checkpoint when a session ends and loads it back with
`resume`, `/memtomem:brief` compiles the project context and the open handoff IDs when the
next session starts, and `/memtomem:harvest` turns finished work and recent commits into
durable memories. BM25 works without an embedding provider; dense
retrieval is optional.

One install bundles:

- **Exact-pinned MCP server** — launched on demand with the reviewed core version
- **Session loop** — `/memtomem:handoff`, `/memtomem:brief`, `/memtomem:harvest`
  (see [Project workflows](../../docs/guides/project-workflows.md))
- **Read workflows** — `/memtomem:search`, `/memtomem:recall`, `/memtomem:status`
- **Explicit workflows** — `/memtomem:remember`, `/memtomem:index`, `/memtomem:setup`

The base plugin does not run background hooks or destructive curation. Install
`memtomem-automation@memtomem` separately to opt into prompt-time retrieval and
write-time indexing.

## What this plugin runs and connects to

- **One local MCP server.** Claude Code starts `memtomem-server` over stdio with
  `uvx --python 3.12 --from 'memtomem[onnx]==0.8.0'`. On first launch uv downloads
  that exact version and its dependencies from PyPI (or the package index your own
  uv configuration names) and caches them. If uv finds no Python 3.12, it also
  downloads a managed CPython 3.12 build from Astral's `python-build-standalone`
  releases; with Python downloads disabled in your uv configuration, the server
  does not start until Python 3.12 is installed. The plugin ships no hooks,
  scripts, or binaries of its own.
- **Local storage.** Memories stay in your Markdown files; the search index is a
  SQLite database at `~/.memtomem/memtomem.db` unless you configure another path.
- **Local search history.** The same database records each `mem_search`: the
  query text, its embedding when an embedding provider is configured, and for
  each result its ID, score, file name and headings (not the memory text). It
  also counts how often each memory is returned. A search made with
  `record=false` records none of this. Each recorded search deletes history
  rows older than 90 days; a store that records no searches keeps the rows it
  has. Bundles before memtomem 0.6.9 also recorded `mem_add`'s duplicate check
  as a search, with the new note's text as the query, and deleted old rows only
  occasionally. Rows they wrote stay after an upgrade until a later recorded
  search finds them older than 90 days; deleting the memory does not remove
  them.
- **What Claude receives.** Search, recall and read results, including memory
  text, headings and source file paths, are returned to Claude Code. They
  become part of the conversation, which Claude Code sends to the model
  provider it is set up to use, under that provider's terms.
- **No other network traffic by default.** Once uv has created that environment,
  the running server makes no network requests in the default configuration: no
  embedding provider (BM25 only), the reranker and LLM features off, and no
  webhook. memtomem itself collects no telemetry or analytics.
- **Network use you opt into:**
  - Embedding and reranker models (fastembed, sentence-transformers) download
    from the Hugging Face Hub on first use, with Hub telemetry turned off for
    those downloads. When a Hub download fails, some fastembed models can fall
    back to archives at `storage.googleapis.com/qdrant-fastembed`.
  - ONNX models run on ONNX Runtime, whose official builds from 1.29 upload
    telemetry to Microsoft on Linux and macOS by default. The plugin launches
    the server with `ORT_DISABLE_TELEMETRY=1`, which turns that upload off, and
    memtomem also calls `onnxruntime.disable_telemetry_events()` before
    creating an ONNX Runtime session (covering Windows TraceLogging/ETW
    events and host processes as well, unless `ORT_DISABLE_TELEMETRY` is
    explicitly set to a falsy value such as `0`).
  - The embedding, reranker, or LLM provider you configure (OpenAI, Cohere,
    Anthropic, Ollama, or any service at an OpenAI-compatible `base_url` you
    choose) receives the text it embeds, reranks, or processes.
  - A configured webhook receives event metadata such as file paths and search
    queries.
  - `mem_fetch` (through `mem_do`) downloads a URL you or Claude supply and
    indexes it; it refuses loopback, private, and link-local addresses.
- **The `mm` CLI is separate.** The plugin does not run it. If you run it
  yourself, two of its commands also use the network when you ask them to:
  `mm session` exports traces to Langfuse when session tracing is enabled, and
  `mm wiki` clones from, pushes to, and pulls from the Git remotes you give it.

claude.ai chat does not start local MCP servers, so use this plugin in Claude
Code, or in Cowork when the session runs on your computer.

## Install

Before installing, inspect existing servers with `/mcp` in Claude Code, then
run the read-only diagnostic from the project you want to inspect:

```bash
uvx --python 3.12 --from "memtomem[all]==0.8.0" mm doctor --claude-mcp
```

The pin is there because installing the plugin does not put `mm` on your PATH —
it registers an MCP server, not the CLI. If you already have the CLI installed,
`mm doctor --claude-mcp` is the same check. Neither is required: `/mcp` plus the
scope-specific removal guidance below covers the same ground by hand.

It reports current registrations and predicts conflicts with this release's
plugin command. The marketplace can serve a plugin newer than that release,
with a different launch command, so repeat the check after installing: it then
reads the installed plugin's own command. Exit codes: `0` no detected conflict,
`1` duplicate risk, `2` incomplete inspection. `--json` provides structured
findings. Keep your
existing uv installation; resolve any manual MCP registration shown by the
check before installing. The check does not intercept `/plugin install`.

Before installation, doctor compares manual registrations with the launch this
release's plugin bundles (`memtomem[onnx]==0.8.0`). After installation, it reads
the actual plugin manifest. Use `/mcp` to verify the session, and repeat the
diagnostic after installation.

```
/plugin marketplace add memtomem/memtomem
/plugin install memtomem@memtomem
```

For project-scoped onboarding, run `claude plugin install memtomem@memtomem --scope project`
from that project directory instead. The [plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md#3-path-a-install-the-claude-code-plugin)
explains effective enablement and disabling a manual server only in that project.

The bundled server includes the ONNX dependencies so existing ONNX/E5 configurations
work without a separate Python installation step. The default remains
`provider=none` (BM25-only); installing the plugin does not enable embeddings.
Model artifacts are fetched only when the configured workflow needs them.

On a completely fresh machine or HOME, initialize the user-owned store once:

```bash
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm init --preset minimal --non-interactive --mcp skip
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm status
```

The plugin intentionally cannot perform this trust-establishing step over MCP.
`--mcp skip` keeps the bootstrap from adding a second MCP registration because
the plugin already supplies the server.
For project-specific memories, preserve the project root and create the
gitignored local tier explicitly:

```bash
cd /path/to/project
uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' mm mem init --scope project_local
```

`/memtomem:setup project` shows the project root and tier that
`mm mem init --dry-run` reports, then runs that same `mm mem init` command once
you confirm. If it cannot run the command, it displays it for you to run.
After that, `/memtomem:setup /path/to/notes` performs a one-shot index and
verifies search. One-shot indexing does not add a watched source directory.
Use `/memtomem:handoff save` to leave a compact, project-local checkpoint for
Claude Code, Codex CLI, or Kimi Code; see the cross-runtime guide below.

If you previously registered the server manually, identical command and
arguments are expected to let Claude suppress the plugin copy. Different
commands can expose duplicate tools; tool visibility does not establish live
process count or database identity. Check `/mcp` for the actual session state.

The `--mcp claude` and `--mcp json` initialization modes now check before
registration. A usable
existing connection is preserved and additional registration is skipped.
Conflicting or uninspectable configurations defer registration; use
`--mcp skip` to initialize the store separately. Failed or timed-out Claude
registration never creates a fallback `.mcp.json`.

To switch to the plugin, remove only the manual entry using the diagnostic's
name and scope, for example `claude mcp remove memtomem -s user`. To keep the
manual setup and the plugin's workflow skills, use the
[skills-only reconciliation](../../docs/guides/mcp-clients.md#keep-manual-mcp-and-plugin-skills).
An omitted or empty plugin MCP config with a usable manual registration passes the
updated diagnostic and initialization preflight. Uninstalling the plugin with
`/plugin uninstall memtomem@memtomem` is still an option if you do not need its skills.
Neither choice removes your uv installation or memories. Custom launch wrappers, managed policies,
and unresolved project approval require manual review; session-only flags
must be checked in `/mcp`. The diagnostic does not execute configured servers.

## Korean keyword search

This plugin starts memtomem without the `korean` extra. If your store uses the
Korean-optimized preset (`search.tokenizer: kiwipiepy`), the server it starts falls
back to another tokenizer and Korean keyword search can miss notes. Running your own
Korean-capable server next to it does not fix that. See
[Korean keyword search with agent plugins](https://github.com/memtomem/memtomem/blob/main/docs/guides/korean-keyword-search.md) for the repair.

## Docs

- [Claude Code & Codex CLI plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md)
  ([한국어](https://github.com/memtomem/memtomem/blob/main/docs/guides/vibe-coding-getting-started-ko.md))
  — initialize one store, install one plugin, and verify a memory round trip
- [Claude Code integration guide](https://github.com/memtomem/memtomem/blob/main/docs/guides/integrations/claude-code.md)
  — setup, optional automation, and CLAUDE.md guidelines
- [memtomem README](https://github.com/memtomem/memtomem) — project overview
- [MCP clients guide](https://github.com/memtomem/memtomem/blob/main/docs/guides/mcp-clients.md)
  — manual registration for other clients
- [Cross-runtime handoff guide](https://github.com/memtomem/memtomem/blob/main/docs/guides/integrations/cross-runtime-handoff.md)
  — sequential Claude Code, Codex CLI, and Kimi Code work on one Mac
