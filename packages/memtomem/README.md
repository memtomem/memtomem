<!-- mcp-name: io.github.memtomem/memtomem -->

# memtomem

[Official website](https://memtomem.com/ltm/) · [한국어](https://memtomem.com/ko/ltm/) · [Try a handoff](https://memtomem.com/ltm/#handoff) · [Documentation](https://memtomem.com/ltm/overview/)

[![Status: beta](https://img.shields.io/badge/status-beta-orange)](https://github.com/memtomem/memtomem#stability)

memtomem saves project notes and decisions as local Markdown files. Your coding agent can find them in a new session using keyword search or, with embeddings enabled, a combination of keyword and semantic search. memtomem is hook-free by default. You and your agent choose what to save. You can rebuild the search index from the Markdown files. Tag edits and working state live only in the database. You can install client hooks separately.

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

If uv cannot download Python 3.12, see [step 2 of the plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md#2-shared-setup-initialize-your-user-memory-store-once). That step also creates a store for personal memories. Project handoffs work without it.

If you already have a manual MCP registration for memtomem, read [Keep manual MCP and plugin skills](https://github.com/memtomem/memtomem/blob/main/docs/guides/mcp-clients.md#keep-manual-mcp-and-plugin-skills) before starting a session with the plugin. Depending on the client, both servers might run, or the client might use only the manual entry. The guide includes a read-only check for each client.

Follow the instructions for your agent.

**Claude Code** installs the plugin for your user account by default. For a single project, see the [plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md#install-with-an-explicit-project-scope).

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

If you no longer have the ID, run `/memtomem:brief` in Claude Code or `$memtomem:memtomem-brief` in Codex CLI to list the active ones. If a command does not appear or the server does not answer, the [plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md) explains how to check the connection.

For OpenCode, Kimi Code, Antigravity, and Cursor, see [Coding agents](https://github.com/memtomem/memtomem#coding-agents) on GitHub. For other MCP clients, follow the [Quick Start](https://github.com/memtomem/memtomem#quick-start) or [let your coding agent set it up](https://github.com/memtomem/memtomem#set-it-up-from-your-coding-agent).

## The session loop

Save a checkpoint before you close a session. You can resume from that checkpoint in the same coding agent or switch to another one.

<p align="center">
  <img src="https://raw.githubusercontent.com/memtomem/memtomem/main/docs/assets/session-loop.svg" width="480" alt="Session 1 in Claude Code runs /memtomem:handoff save, writing one checkpoint record into the project's .memtomem/memories.local Markdown files. Session 2 in Codex CLI runs $memtomem:memtomem-brief to list handoff IDs and updates, then $memtomem:memtomem-handoff resume to load the checkpoint. After work and commits, back in Claude Code, /memtomem:harvest writes decisions, fixes, and preferences back into the same files.">
</p>

The example below shows a handoff from Claude Code to Codex CLI. Your agent’s output may vary.

```text
# End of a session, in Claude Code
> /memtomem:handoff save codex-cli
handoff_id: 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d · scope: project_local · namespace: shared:retry-policy

# Next session, in Codex CLI
> $memtomem:memtomem-brief
Recent updates and active handoff IDs
  - 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d  from claude-code → codex-cli
> $memtomem:memtomem-handoff resume 3f2a9c1e-7b4d-4e8a-9c2f-1d5e6a7b8c9d
git_head matches the live HEAD · worktree clean · in sync with `origin` `refs/heads/main`

# After a few commits, back in Claude Code
> /memtomem:harvest
mode: incremental · saved 2 items · commit-derived: 1 · session-derived: 1
```

- `handoff save` writes a Markdown checkpoint to the project’s `.memtomem/memories.local` directory.
- `brief` lists recent changes and handoff IDs without writing to the store.
- `harvest` saves decisions, bug fixes, and preferences as separate items.

All three run only when you invoke them. The [Project workflows](https://github.com/memtomem/memtomem/blob/main/docs/guides/project-workflows.md) guide lists the commands, modes, and checks for each agent.

## Private by design

The memtomem server stores your Markdown files and search index on your machine. By default, it uses BM25 keyword search with no LLM or reranker and sends no note text to external services.

If you configure an external provider, memtomem may send it text from your notes. Even a request to a loopback address can leave your machine if an HTTP proxy redirects it or a local server forwards it to a hosted model.

MCP tools return note text to the AI client that called them. The client controls what it sends to its model provider. [What leaves your machine](https://github.com/memtomem/memtomem/blob/main/docs/guides/configuration.md#what-leaves-your-machine) lists what each setting sends, when, and where.

## Set it up from your coding agent

Paste a prompt into Claude Code, Codex CLI, or another coding agent. The agent runs the [Quick Start](https://github.com/memtomem/memtomem#quick-start) commands, asks you to choose a preset and storage folder, and shows you the results.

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

## Quick Start

```bash
# 1. Install memtomem with all features (Python 3.12+)
uv tool install --python 3.12 'memtomem[all]'  # or: pipx install 'memtomem[all]'
mm --version

# 2. Configure storage, search, and optional MCP registration
mm init

# 3. Verify a complete memory round trip
mm status
mm add "Deployment checklist uses blue-green rollout" --tags ops
mm search "blue-green"
```

The `--python 3.12` flag requires a copy of Python 3.12 that uv can find or download. By default, uv downloads it if needed. Without the flag, uv may select an older system Python and report `No solution found`.

If you have only a newer Python version and `python-downloads = "never"` or `"manual"`, uv reports `No interpreter found for Python 3.12`. When offline, uv cannot download Python even if the packages are already cached.

To fix this, install Python 3.12 first. The command `uv python install 3.12` works with `"manual"` but cannot download Python with `"never"`. You can also use a newer interpreter you already have. Run `uv tool install --python 3.13 'memtomem[all]'` with your version in place of `3.13`.

The search should return the sentence you just added. `mm add` writes to your configured user memory directory and indexes the entry immediately, so you don’t need a notes folder or a connected editor.

Choose **Minimal** in the setup picker to try keyword search without downloading a model. Run `mm init` later to add semantic search. To index existing files next, run `mm index /path/to/your/notes`.

To use the session loop with Claude Code or Codex CLI, follow the **Install** instructions above. For other agents, see the guides for [OpenCode](https://github.com/memtomem/memtomem/tree/main/packages/opencode-memtomem), [Kimi Code](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-kimi-skills), [Antigravity](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-antigravity-plugin), or [Cursor](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-cursor-plugin).

Register the project memory tier with `cd <your-project> && mm mem init --scope project_local`. Start a new session and run the brief workflow. In Claude Code, use `/memtomem:brief`. The project workflows guide above lists the command for each agent.

The [Claude Code & Codex CLI plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md) ([한국어](https://github.com/memtomem/memtomem/blob/main/docs/guides/vibe-coding-getting-started-ko.md)) shows how to install the plugin, save a memory, and find it again in 10–15 minutes. [Getting Started](https://github.com/memtomem/memtomem/blob/main/docs/guides/getting-started.md) covers other installation options. [MCP Client Setup](https://github.com/memtomem/memtomem/blob/main/docs/guides/mcp-clients.md) covers manual registration for other editors.

`[all]` includes local ONNX embeddings, Korean tokenization, code chunking, the Web UI, Langfuse tracing, and LangGraph Store support. The base package supports Ollama and OpenAI embeddings. Without a provider, it uses BM25 keyword search.

If you enable OpenAI embeddings, a cloud LLM, or the Cohere reranker, memtomem sends note text to that service. See [What leaves your machine](https://github.com/memtomem/memtomem/blob/main/docs/guides/configuration.md#what-leaves-your-machine). See the [optional extras table](https://github.com/memtomem/memtomem/blob/main/docs/guides/getting-started.md#optional-extras) for smaller bundles.

If `mm` is missing from your `PATH`, run `uv tool update-shell` and open a new shell. If uv uses a stale package, repeat the installation with `--refresh`.

To upgrade an existing uv tool installation, run `mm upgrade`. It keeps the extras it detects and stops running servers first on macOS and Linux (see the [CLI reference](https://github.com/memtomem/memtomem/blob/main/docs/guides/reference/data-config-cli.md#cli-reference)).

> memtomem is the long-term-memory store. [memtomem-stm](https://github.com/memtomem/memtomem-stm) is an optional MCP proxy that can add related notes to tool responses, compress them, and cache results.

## Works with

- **Coding agents:** plugins (a skill bundle for Kimi Code) for [Claude Code](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-claude-plugin), [Codex CLI](https://github.com/memtomem/memtomem/tree/main/plugins/memtomem), [OpenCode](https://github.com/memtomem/memtomem/tree/main/packages/opencode-memtomem), [Kimi Code](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-kimi-skills), [Antigravity](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-antigravity-plugin), and [Cursor](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-cursor-plugin) share one local store. The Antigravity and Cursor plugins are [experimental](https://github.com/memtomem/memtomem#stability).
- **LangGraph:** [`langchain-memtomem`](https://pypi.org/project/langchain-memtomem/) is a LangGraph `BaseStore` whose `search(query=...)` runs memtomem's search pipeline over an index the store owns.
- **Hermes Agent:** the [plugin](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-hermes-plugin) and the [memory provider](https://github.com/memtomem/memtomem/tree/main/packages/memtomem-hermes-memory) are listed in the Hermes plugin catalog as `memtomem` and `memtomem-memory`. The provider adds relevant notes to each Hermes turn and can mirror Hermes's built-in memory into memtomem (off by default).

The [Works with](https://github.com/memtomem/memtomem#works-with) section on GitHub also covers the Claude Code automation plugin and which hosts run the session loop.

## What else is inside

| Storage and search | Management | Integrations |
|---|---|---|
| Markdown is the source of truth; the search index is rebuilt from it (database-only state such as tag edits is not) | Web UI for search, sources, tags, timeline, and dedup (`mm web`; `--dev` adds the maintainer pages) | Agents load nine core MCP tools and use `mem_do` for other actions |
| Hybrid search: BM25 (FTS5) + dense vectors (sqlite-vec) merged by Reciprocal Rank Fusion | Namespaces, auto-derived from folder names and labelled from the Web UI | [Context Gateway](https://github.com/memtomem/memtomem/blob/main/docs/guides/context-gateway.md): keep Skills, Commands, and Subagents in one Store and push them to your AI runtimes |
| Semantic chunking: heading-aware Markdown, AST-based Python, tree-sitter JS/TS, structure-aware JSON/YAML/TOML | Maintenance: near-duplicate detection with merge, time-based decay, TTL expiration, auto-tagging | [Pinned Context](https://github.com/memtomem/memtomem/blob/main/docs/guides/pinned-context.md): small user/project/agent Markdown blocks composed ahead of retrieved memory |
| Incremental indexing: chunk-level SHA-256 diff, so only changed chunks are re-embedded | Scheduled jobs for compaction, decay, dead-link cleanup, and dedup scans | LangGraph `MemtomemBaseStore`, plus the [Hybrid Store](https://github.com/memtomem/memtomem/blob/main/docs/guides/langgraph-hybrid-store.md) with SQLite persistence and BM25/dense/RRF retrieval |
| Export and import as JSON bundles ([experimental](https://github.com/memtomem/memtomem#stability)) | Scriptable CLI: `--json` output on status, search, recall, and the write commands; `mm warmup` pre-loads local models | Multilingual by default: English, Korean, Japanese, and Chinese through the local `multilingual-e5-small` ONNX model (`bge-m3` remains available) |

The [complete MCP table](https://github.com/memtomem/memtomem/blob/main/docs/guides/mcp-clients.md#available-mcp-tools) lists every tool by category.

## Documentation

Full documentation lives in the [memtomem GitHub repo](https://github.com/memtomem/memtomem) and at [memtomem.com](https://memtomem.com):

| Guide | Topic |
|-------|-------|
| [Getting Started](https://github.com/memtomem/memtomem/blob/main/docs/guides/getting-started.md) | **Start here** — install, configure, save and find your first memory |
| [Plugin quickstart](https://github.com/memtomem/memtomem/blob/main/docs/guides/plugin-quickstart.md) | Save and find a memory from Claude Code or Codex CLI in 10–15 minutes |
| [한국어 바이브코딩 빠른 시작](https://github.com/memtomem/memtomem/blob/main/docs/guides/vibe-coding-getting-started-ko.md) | Claude Code·Codex CLI에서 10~15분 안에 기억 저장·검색 |
| [Project workflows](https://github.com/memtomem/memtomem/blob/main/docs/guides/project-workflows.md) | handoff, brief, and harvest: modes, checks, and names per host |
| [MCP Client Setup](https://github.com/memtomem/memtomem/blob/main/docs/guides/mcp-clients.md) | Connect Claude Code, Cursor, Codex, and other clients |
| [All guides](https://github.com/memtomem/memtomem/blob/main/docs/guides/README.md) | Reference, configuration, embeddings, operations, and more, in a suggested reading order |
| [memtomem-stm](https://github.com/memtomem/memtomem-stm) | Optional STM proxy for proactive memory surfacing (separate package) |

## License

Apache License 2.0 — see [LICENSE](https://github.com/memtomem/memtomem/blob/main/LICENSE) for details.
