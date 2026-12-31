# memtomem

**English** · [한국어](README.ko.md)

[Official website](https://memtomem.com/ltm/) · [한국어](https://memtomem.com/ko/ltm/) · [Try a handoff](https://memtomem.com/ltm/#handoff) · [Documentation](https://memtomem.com/ltm/overview/) · [Python SDK docs](https://memtomem.com/developers/memtomem/)

> Stop in one coding agent and pick the work up in another. memtomem saves what was done, what was decided, and what comes next as Markdown files on your machine. The next agent checks that record against your live Git repository before it continues.

[![PyPI](https://img.shields.io/pypi/v/memtomem)](https://pypi.org/project/memtomem/)
[![Downloads](https://img.shields.io/pypi/dm/memtomem)](https://pypi.org/project/memtomem/)
[![Python](https://img.shields.io/pypi/pyversions/memtomem)](https://pypi.org/project/memtomem/)
[![GitHub stars](https://img.shields.io/github/stars/memtomem/memtomem)](https://github.com/memtomem/memtomem/stargazers)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](LICENSE)
[![Status: beta](https://img.shields.io/badge/status-beta-orange)](#stability)
[![memtomem/memtomem MCP server](https://glama.ai/mcp/servers/memtomem/memtomem/badges/score.svg)](https://glama.ai/mcp/servers/memtomem/memtomem)

<p align="center">
  <img src="docs/assets/handoff-demo.gif" width="720" alt="Claude Code caps a retry function at three tries and defers jitter, then runs /memtomem:handoff save. Codex CLI resumes the handoff, compares it with Git, reruns the five tests, and asks whether to commit.">
</p>

<p align="center"><sub>Real output from <code>claude -p</code> and <code>codex exec</code>. Timing edited.</sub></p>

memtomem is hook-free by default. You and your agent choose what to save, and you can find it later with keyword search or, with embeddings enabled, a combination of keyword and semantic search.

**[Try the Web UI in your browser](https://memtomem.github.io/memtomem/)** with sample notes. You don’t need to install anything. What you type stays in your browser.

## Install

One command installs memtomem, connects your coding agents, and shows a memory it found.

**macOS and Linux**

```bash
curl -fsSL https://raw.githubusercontent.com/memtomem/memtomem/main/install.sh | sh
```

**Windows**

```powershell
powershell -ExecutionPolicy Bypass -c "irm https://raw.githubusercontent.com/memtomem/memtomem/main/install.ps1 | iex"
```

It asks no questions and needs no administrator rights. If [uv](https://docs.astral.sh/uv/) is missing, it installs uv, which downloads Python 3.12 when needed. Then it installs `memtomem[all]` and runs `mm setup`:

- It creates your memory store, unless you have one. An existing store keeps its settings.
- It indexes the memory files Claude Code and Codex CLI already keep, or writes one first note.
- It connects each agent it finds: Claude Code, Codex CLI, Cursor, Antigravity CLI, OpenCode, Kimi Code, Hermes Agent, and OpenClaw.

The first run downloads about 580 MB (Linux, arm64). The semantic search model takes about 490 MB on disk. If the model can't be downloaded, setup uses keyword search and prints the commands that turn semantic search on later. To skip the model, add `-s -- --preset minimal` after `sh`. To disconnect the agents again, run `mm setup --undo`; for some agents it prints a command for you to run. Alpine Linux isn't supported.

To do the same steps yourself, install [uv](https://docs.astral.sh/uv/getting-started/installation/) first. It includes `uvx`, which the plugins use to start the memtomem server. Install and sign in to your coding agent ([Claude Code](https://code.claude.com/docs/en/quickstart), [Codex CLI](https://learn.chatgpt.com/docs/codex/cli)). Then install the `mm` CLI.

```bash
uv tool install --python 3.12 'memtomem[all]'
```

Both the CLI and the plugin server require a copy of Python 3.12 that uv can find or download. If your shell cannot find `mm`, run `uv tool update-shell` and open a new shell.

If uv cannot download Python 3.12, see [step 2 of the plugin quickstart](docs/guides/plugin-quickstart.md#2-shared-setup-initialize-your-user-memory-store-once). That step also creates a store for personal memories. Project handoffs work without it.

If you already have a manual MCP registration for memtomem, read [Keep manual MCP and plugin skills](docs/guides/mcp-clients.md#keep-manual-mcp-and-plugin-skills) before starting a session with the plugin. Depending on the client, both servers might run, or the client might use only the manual entry. The guide includes a read-only check for each client.

Follow the instructions for your agent.

**Claude Code** installs the plugin for your user account by default. For a single project, see the [plugin quickstart](docs/guides/plugin-quickstart.md#install-with-an-explicit-project-scope).

```bash
claude plugin marketplace add memtomem/memtomem
claude plugin install memtomem@memtomem
```

**Codex CLI**

```bash
codex plugin marketplace add memtomem/memtomem
codex plugin add memtomem@memtomem
```

Run this command at the root of each Git repository where you want to save project memories. It creates `.memtomem/memories.local` and adds it to `.gitignore`.

```bash
mm mem init --scope project_local
```

### Your first handoff

1. Start a new session from the same Git root and work on something as usual.
2. Before you close the session, run `/memtomem:handoff save` in Claude Code or `$memtomem:memtomem-handoff save` in Codex CLI. The agent prints a `handoff_id`.
3. Start another session from the same Git root, in either agent. Run `/memtomem:handoff resume <handoff_id>` in Claude Code or `$memtomem:memtomem-handoff resume <handoff_id>` in Codex CLI. The agent compares the checkpoint with your repository before it continues.

If you no longer have the ID, run `/memtomem:brief` in Claude Code or `$memtomem:memtomem-brief` in Codex CLI to list the active ones. If a command does not appear or the server does not answer, the [plugin quickstart](docs/guides/plugin-quickstart.md) explains how to check the connection.

For OpenCode, Kimi Code, Antigravity, and Cursor, see [Coding agents](#coding-agents). For other MCP clients, follow the [Quick Start](#quick-start) or [let your coding agent set it up](#set-it-up-from-your-coding-agent).

## The session loop

Save a checkpoint before you close a session. You can resume from that checkpoint in the same coding agent or switch to another one.

<p align="center">
  <img src="docs/assets/session-loop.svg" width="480" alt="Session 1 in Claude Code runs /memtomem:handoff save, writing one checkpoint record into the project's .memtomem/memories.local Markdown files. Session 2 in Codex CLI runs $memtomem:memtomem-brief to list handoff IDs and updates, then $memtomem:memtomem-handoff resume to load the checkpoint. After work and commits, back in Claude Code, /memtomem:harvest writes decisions, fixes, and preferences back into the same files.">
</p>

The example below shows a handoff from Claude Code to Codex CLI. Your agent’s output may vary.

```text
# End of a session, in Claude Code
> /memtomem:handoff save codex-cli
handoff_id: 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d
scope: project_local · namespace: shared:retry-policy · 1 file written, 2 chunks indexed

# Next session, in Codex CLI
> $memtomem:memtomem-brief
Recent updates and active handoff IDs
  - 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d  from claude-code → codex-cli
    load it with: $memtomem:memtomem-handoff resume 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d
> $memtomem:memtomem-handoff resume 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d
git_head matches the live HEAD · worktree clean · in sync with `origin` `refs/heads/main`

# After a few commits, back in Claude Code
> /memtomem:harvest
mode: incremental · 4 of the latest 10 commits not yet reviewed
saved 2 items · commit-derived: 1 · session-derived: 1
```

- `handoff save` writes a Markdown checkpoint to the project’s `.memtomem/memories.local` directory.
- `brief` lists recent changes and handoff IDs without writing to the store.
- `harvest` saves decisions, bug fixes, and preferences as separate items.

All three run only when you invoke them. They never run in the background. The [Project workflows](docs/guides/project-workflows.md) guide lists the commands, modes, and checks for each agent.

## Why memtomem?

- **Edit your notes directly.** You can read, edit, and version the `.md` files with your usual tools. Rebuilding the search index restores day-file namespaces. Tag edits and working state live only in the database ([what a rebuild restores](docs/guides/reference.md#what-a-rebuild-restores)).
- **Choose what to save.** Use CLI commands or MCP tools such as `mm add`, `mem_add`, and `mem_index`. You can install or remove client hooks separately.
- **Share a store across tools.** Claude Code, Codex CLI, OpenCode, Kimi Code, and Antigravity share one local store, and any MCP client can search it. Hermes Agent can use the same store through its [plugin and memory provider](#agent-frameworks). LangGraph apps can search their own stores with [`langchain-memtomem`](packages/langchain-memtomem/). [memtomem-stm](https://github.com/memtomem/memtomem-stm) is an optional proxy that adds relevant memories to tool responses.

## Private by design

The memtomem server stores your Markdown files and search index on your machine. By default, it uses BM25 keyword search with no LLM or reranker and sends no note text to external services.

If you configure an external provider, memtomem may send it text from your notes. Even a request to a loopback address can leave your machine if an HTTP proxy redirects it or a local server forwards it to a hosted model.

MCP tools return note text to the AI client that called them. The client controls what it sends to its model provider. [What leaves your machine](docs/guides/configuration.md#what-leaves-your-machine) lists what each setting sends, when, and where.

## Set it up from your coding agent

Paste a prompt into Claude Code, Codex CLI, or another coding agent. The agent runs the [Quick Start](#quick-start) commands, asks you to choose a preset and storage folder, and shows you the results.

**Install and verify:**

```text
Install memtomem on this computer by following
https://github.com/memtomem/memtomem#quick-start.
If a ~/.memtomem folder already exists, memtomem is already set up here: stop and
tell me, and change nothing.
Otherwise ask me which preset to use (minimal, english, or korean) and which folder
should hold my memories, then run `uv tool install --python 3.12 'memtomem[all]'` and
`mm init --non-interactive --preset <preset> --memory-dir <folder> --mcp skip`.
Verify with `mm add "memtomem setup check" --file setup-check.md` (pick another file
name if that one exists) and a `mm search` that finds it, and show me both outputs.
If a command fails, stop and show me the error instead of working around it.
Do not edit, move, or delete my existing notes, and do not install any hooks.
Finish by telling me which plugin under "Works with" connects this agent.
```

**Something looks wrong:**

```text
Check my memtomem setup with read-only commands: run `mm doctor` and `mm memory doctor`,
then list each finding with the command that would fix it. Ask me before you run any fix.
```

To run the commands yourself, follow the Quick Start below.

## Quick Start

### 1. Install

```bash
uv tool install --python 3.12 'memtomem[all]'   # or: pipx install 'memtomem[all]'
mm --version                                    # verify install
```

The `--python 3.12` flag requires a copy of Python 3.12 that uv can find or download. By default, uv downloads it if needed. Without the flag, uv may select an older system Python and report `No solution found`.

If you have only a newer Python version and `python-downloads = "never"` or `"manual"`, uv reports `No interpreter found for Python 3.12`. When offline, uv cannot download Python even if the packages are already cached.

To fix this, install Python 3.12 first. The command `uv python install 3.12` works with `"manual"` but cannot download Python with `"never"`. You can also use a newer interpreter you already have. Run `uv tool install --python 3.13 'memtomem[all]'` with your version in place of `3.13`.

`[all]` includes ONNX dense embeddings, the Korean tokenizer, the code chunker, and the Web UI (about 440 MB on macOS and 515 MB on Linux, before model downloads). Ollama and OpenAI embeddings require no extra packages. For a smaller installation, see [Other install options](#minimal-install).

### 2. Setup

```bash
mm init                               # preset picker, then memory_dir + MCP
```

Choose a preset. You’ll only need to specify the memory directory and configure MCP registration.

- **Minimal** (BM25 keyword search, no model download)
- **English (Recommended)** (ONNX `multilingual-e5-small` with automatic provider detection)
- **Korean-optimized** (ONNX `multilingual-e5-small` with the `kiwipiepy` tokenizer)

All three presets leave reranking off. Choose **Advanced** for the full 10-step wizard.

If you start with **Minimal**, run `mm init` later to add semantic search. For automation, `mm init --non-interactive` picks the minimal preset without prompts. See [Embeddings](docs/guides/embeddings.md) to compare models and providers.

The presets keep embeddings on your machine. Choosing OpenAI embeddings, a cloud LLM, or the Cohere reranker sends note text to that service ([What leaves your machine](docs/guides/configuration.md#what-leaves-your-machine)).

<a id="3-use"></a>
### 3. Verify a complete memory round trip

```bash
mm status
mm add "Deployment checklist uses blue-green rollout" --tags ops
mm search "blue-green"
```

The last command should return the sentence you added. `mm add` writes it to your user memory directory and indexes it immediately. You don’t need an existing notes folder or a connected editor. To include existing notes in the same index, run `mm index /path/to/your/notes`.

### 4. Connect your coding agent

For Claude Code and Codex CLI, follow the instructions under [Install](#install). [OpenCode](packages/opencode-memtomem/), [Kimi Code](packages/memtomem-kimi-skills/), [Antigravity](packages/memtomem-antigravity-plugin/), and [Cursor](packages/memtomem-cursor-plugin/) have separate installation guides.

Run the following command in your project to register the memory tier for session checkpoints.

```bash
cd <your-project> && mm mem init --scope project_local
```

In a new Claude Code session, run `/memtomem:brief`. For the equivalent command in other agents, see the [Project workflows](docs/guides/project-workflows.md) guide. The [Claude Code & Codex CLI plugin quickstart](docs/guides/plugin-quickstart.md) ([한국어](docs/guides/vibe-coding-getting-started-ko.md)) shows how to install the plugin, save a memory, and find it again in 10–15 minutes. For Windsurf, Claude Desktop, Gemini CLI, other MCP clients, and registering Cursor by hand instead of through the plugin, see [MCP Client Setup](docs/guides/mcp-clients.md). To verify the connection, ask your client to call `mem_status`.

<a id="4-web-ui-optional"></a>
### 5. Open the Web UI (optional)

```bash
mm web                # dashboard on http://127.0.0.1:8080
mm web -b             # run in the background; logs go to ~/.memtomem/logs/web.log
mm web stop           # stop the tracked Web UI process
```

`mm web` opens the standard dashboard. `mm web --dev` (or `MEMTOMEM_WEB__MODE=dev`) adds maintainer pages such as Sessions, Working Memory, and Health Report.

You can also try the [browser demo](https://memtomem.github.io/memtomem/) with sample notes. You can search, add a memory, and edit tags. The demo blocks other changes and resets when you reload the page.

<details>
<summary><b>Other install options</b></summary>

<a id="minimal-install"></a>
**Minimal** (no bundled model, about 70 MB):
```bash
uv tool install --python 3.12 memtomem   # no extras — no local ONNX model, Web UI or Korean tokenizer until you add them; Ollama/OpenAI embeddings still work
```
This command requires a copy of Python 3.12 that uv can find or download. For troubleshooting, see [1. Install](#1-install).

To add features later, run a command such as `uv tool install --reinstall 'memtomem[onnx,web]'`. See the [extras table](docs/guides/getting-started.md#optional-extras). Both `--reinstall` and `mm upgrade --extras` replace the full set of extras, so list every one you want to keep. A plain `mm upgrade` keeps the extras it detects.

**Project-scoped** (per-project isolation):
```bash
uv add 'memtomem[all]' && uv run mm init    # all commands need `uv run` prefix
```

**No install** (uvx on demand):
```bash
claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- uvx --python 3.12 --isolated --from "memtomem[all]==0.8.0" memtomem-server
```

This command requires a copy of Python 3.12 that uv can find or download. For troubleshooting, see [1. Install](#1-install). If you only have a newer version of Python, use it to install memtomem and register `-- memtomem-server` as shown in the [MCP clients guide](docs/guides/mcp-clients.md#1-claude-code).

</details>

<details>
<summary><b>Troubleshooting the install</b></summary>

- **`mm --version` shows an older version than the [latest release](https://github.com/memtomem/memtomem/releases)** right after installing: `uv` is likely serving cached PyPI metadata. Re-run with `uv tool install 'memtomem[all]' --refresh`, or clear the cache first with `uv cache clean memtomem`. To upgrade an existing uv tool install, use `mm upgrade` rather than re-running `uv tool install`; see the [CLI reference](docs/guides/reference/data-config-cli.md#cli-reference) for what it preserves and stops.
- **`mm: command not found`**: `uv tool install` drops the shim into `~/.local/bin`, which is not on `$PATH` in fresh shells on macOS/Linux. Run `uv tool update-shell`, then open a new shell and re-run `mm --version`.
- **Duplicate tools after upgrading the Claude plugin**: re-check `/mcp` after reloading. The plugin launches `memtomem[onnx]==0.8.0`. A manual registration whose launch differs — base-only `memtomem`, or the ONNX launch pinned to an earlier release — no longer matches for deduplication. Confirm the manual entry's name and scope, then align its launch command with the plugin or remove the redundant registration.
- **Indexing vs. discovery (Claude Code)**: provider memory folders that setup auto-discovers (such as `~/.claude/projects/*/memory/`) are added to the search *index*. That is separate from the Web UI's opt-in Context Gateway scan of `~/.claude/projects/`, which discovers project *roots* for Skills, Commands, and Subagents; see [Configuration → Context Gateway](docs/guides/configuration.md#context-gateway).

</details>

## Works with

The [**memtomem**](https://pypi.org/project/memtomem/) core package includes the MCP server, CLI, Web UI, hybrid search, and storage. [**memtomem-stm**](https://github.com/memtomem/memtomem-stm) is an optional proxy that can add relevant memories to MCP tool responses.

| Use it from | For | Start here |
|---|---|---|
| **A coding agent** | Saving and resuming project memory across sessions and tools | [Coding agents](#coding-agents) |
| **Any MCP client** | Searching and writing the store with nine core tools | [MCP Client Setup](docs/guides/mcp-clients.md) |
| **The terminal** | Indexing, health checks, scripts (`--json` output) | [CLI reference](docs/guides/reference/data-config-cli.md#cli-reference) |
| **A browser** | Browsing sources, tags, the timeline, and duplicates (`mm web`) | [Web UI](docs/guides/reference/operations.md) |
| **Agent frameworks** | LangGraph stores and Hermes Agent memory | [Agent frameworks](#agent-frameworks) |

### Coding agents

| Package | What it adds | Session loop |
|---------|--------------|--------------|
| [**Claude Code plugin**](packages/memtomem-claude-plugin/) | Exact-pinned MCP server and slash-command workflows | handoff · brief · harvest |
| [**Claude Code automation plugin**](packages/memtomem-claude-automation-plugin/) | Optional hooks for prompt-time search and write-time indexing | — |
| [**Codex plugin**](plugins/memtomem/) | Exact-pinned MCP server and skills for Codex CLI | handoff · brief · harvest |
| [**opencode-memtomem**](packages/opencode-memtomem/) | Exact-pinned MCP server, commands, and read skills for OpenCode | handoff · brief · harvest |
| [**Kimi Code skills**](packages/memtomem-kimi-skills/) | Skill bundle for Kimi Code (not a plugin) | handoff · brief · harvest |
| [**Antigravity CLI plugin**](packages/memtomem-antigravity-plugin/) | Exact-pinned MCP server and skills for `agy` — [experimental](#stability) | handoff · brief · harvest |
| [**Cursor plugin**](packages/memtomem-cursor-plugin/) | Exact-pinned MCP server and skills for Cursor — [experimental](#stability) | handoff · brief · harvest |

### Agent frameworks

| Package | What it adds | Session loop |
|---------|--------------|--------------|
| [**langchain-memtomem**](packages/langchain-memtomem/) | A LangGraph `BaseStore`, `MemtomemPipelineStore`, whose `search(query=...)` runs memtomem's search pipeline over an index the store owns; `pip install langchain-memtomem` | — |
| [**Hermes Agent plugin**](packages/memtomem-hermes-plugin/) | Exact-pinned MCP server and the search, recall, status, remember, index, and setup skills; listed in the Hermes plugin catalog as `memtomem` | — (needs a project root) |
| [**Hermes memory provider**](packages/memtomem-hermes-memory/) | Memory provider that adds relevant notes to each Hermes turn, and can mirror Hermes's built-in memory into memtomem (`mirror_writes`, off by default); listed in the Hermes plugin catalog as `memtomem-memory` | — |

## What else is inside

| Your memory, your files | Operate it | Plug it in |
|---|---|---|
| You can rebuild the search index from Markdown files. Tag edits and other database-only changes won’t be restored. | [Web UI](docs/guides/reference/operations.md) for search, sources, tags, timeline, and dedup (`mm web`) | Agents load nine core MCP tools and use `mem_do` for other actions |
| Hybrid search: BM25 keyword + dense vector + RRF fusion in one query | [Namespaces](docs/guides/reference/organization-maintenance.md), auto-derived from folder names and labelled from the Web UI | [Context Gateway](docs/guides/context-gateway.md): keep Skills, Commands, and Subagents in one Store and push them to your AI runtimes |
| Semantic chunking: heading-aware Markdown, AST-based Python, tree-sitter JS/TS, structure-aware JSON/YAML/TOML | [Maintenance](docs/guides/reference/organization-maintenance.md): near-duplicate detection, time-based decay, TTL expiration, auto-tagging | [Pinned Context](docs/guides/pinned-context.md): small user/project/agent Markdown blocks composed ahead of retrieved results |
| Incremental indexing: chunk-level SHA-256 diff, so only changed chunks are re-embedded | [Scheduled jobs](docs/guides/reference/automation.md) for compaction, decay, dead-link cleanup, and dedup scans | LangGraph `MemtomemBaseStore`, plus the [Hybrid Store](docs/guides/langgraph-hybrid-store.md) with SQLite persistence and BM25/dense/RRF retrieval; [`langchain-memtomem`](packages/langchain-memtomem/) runs memtomem's search pipeline as a LangGraph store |
| | [Scriptable CLI](docs/guides/reference/data-config-cli.md#cli-reference): `--json` output on status, search, recall, and the write commands; `mm warmup` pre-loads local models | [memtomem-stm](https://github.com/memtomem/memtomem-stm): optional proxy for proactive surfacing, compression, and caching |

## Stability

memtomem is beta (`0.x`). The nine core MCP tools, the `mm` CLI, and the format of your memory files and config files change only with an `Upgrading` note in the [CHANGELOG](CHANGELOG.md), and behind a deprecation window where one is possible. Other features are supported — maintained, with their changes recorded in the CHANGELOG — without that guarantee. Feedback is welcome: [Issues](https://github.com/memtomem/memtomem/issues) · [Discussions](https://github.com/memtomem/memtomem/discussions).

These are **experimental** — their behaviour, output, or format can still change or go away without an `Upgrading` note or a window, because a decision that shapes them is still open or an LLM writes what they produce:

- **Multi-agent memory** — `mem_agent_register`, `mem_agent_search`, `mem_agent_share`, and per-agent session scopes (`mem_session_start` with `agent_id`). Open decisions: [#1477](https://github.com/memtomem/memtomem/issues/1477), [#1478](https://github.com/memtomem/memtomem/issues/1478).
- **Memory export and import bundles** — `mem_export` / `mem_import` and the Web export/import. How a backup made before 0.7.0 (bundle v1–v3) that holds project memories should be restored is still open.
- **LLM-written output** — anything memtomem's configured LLM (`MEMTOMEM_LLM__ENABLED=true`) writes: LLM auto-tagging and entity extraction, `strategy="llm"` query expansion, LLM consolidation and policy summaries, session auto-summaries, source summaries (`indexing.auto_summarize`), and contextual chunk enrichment (`indexing.enrich_chunk_context`). The rule-based modes beside them are supported.
- **Claude projects scan** in the Context Gateway (`MEMTOMEM_CONTEXT_GATEWAY__EXPERIMENTAL_CLAUDE_PROJECTS_SCAN`).
- **Duplicate brief** on `mem_dedup_scan` (`MEMTOMEM_MAINTENANCE__EXPERIMENTAL_DUPLICATE_BRIEF`): the evidence lines it adds under each member of a candidate pair, and their wording.
- **Antigravity CLI plugin** ([`packages/memtomem-antigravity-plugin/`](packages/memtomem-antigravity-plugin/)).
- **Cursor plugin** ([`packages/memtomem-cursor-plugin/`](packages/memtomem-cursor-plugin/)).

## Documentation

Read the [LTM documentation](https://memtomem.com/ltm/overview/) online or browse the Markdown files in this repo.

| Guide | Description |
|-------|-------------|
| [Getting Started](docs/guides/getting-started.md) | Install, configure, save and find your first memory |
| [Python SDK quickstart](https://memtomem.com/developers/memtomem/) | Save and search notes, [choose a store](https://memtomem.com/developers/memtomem/stores/), or browse the [API reference](https://memtomem.com/developers/memtomem/api/) |
| [Plugin quickstart](docs/guides/plugin-quickstart.md) | Save and find a memory from Claude Code or Codex CLI in 10–15 minutes |
| [한국어 바이브코딩 빠른 시작](docs/guides/vibe-coding-getting-started-ko.md) | Claude Code·Codex CLI에서 10~15분 안에 기억 저장·검색 |
| [Project workflows](docs/guides/project-workflows.md) | handoff, brief, and harvest: modes, checks, and names per host |
| [MCP Client Setup](docs/guides/mcp-clients.md) | Editor-specific configuration |
| [Use cases](docs/guides/use-cases.md) | Nine runnable scenarios for multi-tool developers, personal knowledge bases, and teams |
| [All guides](docs/guides/README.md) | Reference, configuration, embeddings, operations, and more, in a suggested reading order |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup instructions and the contributor guide. New here? Start with an issue labelled [`good first issue`](https://github.com/memtomem/memtomem/labels/good%20first%20issue).

## License

[Apache License 2.0](LICENSE). Contributions are accepted under the terms of the [Contributor License Agreement](CLA.md).
