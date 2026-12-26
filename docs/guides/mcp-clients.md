# MCP Client Configuration Guide

**Audience**: anyone connecting memtomem to an AI editor
**Prerequisite**: [Getting Started](getting-started.md) complete (embedding path picked — BM25 default, or ONNX / Ollama / OpenAI via the wizard; optional cross-encoder reranker)
**Estimated Time**: ~5 minutes

> **Which editor should I use?**
> Any MCP-compatible editor works. If you're new, **Claude Code** is recommended — it has the simplest setup (one command).

### Key distinction

| Command | What it is | When to use |
|---------|-----------|-------------|
| `memtomem-server` | **MCP server** — runs in the background, connects to your editor | Use this in MCP config |
| `memtomem serve` | The same stdio server, reached through the CLI | Valid anywhere; it exists for launchers that can append an argument but not pick the executable, which is what the registry record needs |
| `memtomem` (or `mm`) | **CLI tool** — terminal commands for search, index, etc., plus `serve` | Terminal use |

> **Common mistake**: a bare `memtomem` in your MCP config will fail — the client
> gets the CLI's help text and a process that exits. `memtomem-server` is the
> entry point to reach for. `memtomem serve` is the one exception: it starts the
> same stdio server and exists because a registry entry launches
> `uvx <distribution>` and can only append arguments. It is stdio-only; network
> transports and their flags live on `memtomem-server`.

Normal registrations contain the server command and, for a client that runs
memtomem's `harvest` workflow (Claude Code, Codex, OpenCode, Kimi Code,
Antigravity CLI), `MEMTOMEM_EXTRA_TOOLS=mem_update_coverage`. That variable is not a
setting: it exposes the one tool the workflow needs outside `topic` mode, and
the server reads it at launch, before any configuration, so `config.json`
cannot provide it. A registration `mm init` writes from a source checkout or a
project (`uv run --directory …`) also carries `UV_PROJECT_ENVIRONMENT` when
`mm init` ran with it set to a non-empty value; an existing entry that
`mm init` reuses instead of re-adding is not rewritten. Settings come from
`~/.memtomem/config.json`, written by `mm init`. Put a setting in the `env`
block only when you deliberately want that client to override the saved
configuration; environment variables have the highest precedence.

### Listed in the MCP Registry

memtomem is published to the official
[MCP Registry](https://registry.modelcontextprotocol.io) as:

```
io.github.memtomem/memtomem
```

That name is the canonical identifier for this server. The registry describes
itself as
["intended to be consumed primarily by downstream aggregators"](https://github.com/modelcontextprotocol/registry)
such as marketplaces — you can query it directly, but its main audience is the
tools built on top of it. So what the listing buys you is **discovery**:
anything indexing the registry can find memtomem and read how to launch it,
without this guide.

The listing does **not** describe the same launch as the sections below, and the
difference is worth knowing. The record runs the base distribution — `uvx
memtomem serve`, no extras, no version pin. The sections here mostly register
the installed `memtomem-server`, and the uvx examples pin
`memtomem[all]==<version>`. All three reach the same stdio server, but they do
not give it the same dependencies: the record's environment has no ONNX
embeddings and no Web UI unless your saved configuration does not need them.

Whether a client can install from that name depends on the client and on the
package type — some tools do resolve registry records directly, and support is
uneven. If yours does not, follow your editor's section; the listing does not
replace those instructions.

---

**Jump to your editor**

- [1. Claude Code](#1-claude-code)
- [2. Cursor](#2-cursor)
- [3. Windsurf](#3-windsurf)
- [4. Claude Desktop](#4-claude-desktop)
- [5. Gemini CLI](#5-gemini-cli)
- [6. Kimi Code](#6-kimi-code)
- [7. Codex CLI](#7-codex-cli)
- [8. OpenCode](#8-opencode)
- [9. Antigravity](#9-antigravity)
- [10. Verifying Your Connection](#10-verifying-your-connection)
- [11. Environment Variable Overrides](#11-environment-variable-overrides)
- [12. Network transports (advanced)](#12-network-transports-advanced)
- [Troubleshooting](#troubleshooting)
- [Next Steps](#next-steps)

## 1. Claude Code

### Pick a scope

Choose one of three Claude Code installation scopes based on who needs
access to the server.

| Scope | Flag | Shared with | Storage |
|-------|------|-------------|---------|
| local (default) | `-s local` (or omit `-s`) | This project × this user only | `~/.claude.json` → `projects."<cwd>".mcpServers` |
| project | `-s project` (or commit `.mcp.json`) | Everyone who clones the repo | `<project-root>/.mcp.json` |
| user | `-s user` | This user across every project | `~/.claude.json` → top-level `mcpServers` |

Precedence is `local > project > user`, so a `local` entry can override
a shared team `project` server when you need to test with personal
credentials.

> **Different axis from memtomem's canonical tier.** The `-s local /
> -s project / -s user` flag above selects where Claude Code records
> the MCP server entry; memtomem's own canonical artifacts (agents,
> skills, commands, memory) carry an independent `user / project_shared
> / project_local` **tier** (ADR-0016) chosen per write via `mm context
> ... --scope=<tier>`. Keeping the two axes separate is intentional —
> server registration and canonical residency are unrelated decisions.

### Add via command (`local` / `user`)

```bash
# Local scope (default) — this project only, not committed
claude mcp add memtomem -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- memtomem-server

# User scope — available in every project
claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- memtomem-server

# Source (if running from git clone)
# claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- uv run --directory /path/to/memtomem memtomem-server
```

Both write to `~/.claude.json` — no need to edit that file by hand.

These commands reuse the persistent environment that provides `mm`. If you
intentionally do not install memtomem, replace `memtomem-server` with `uvx
--python 3.12 --isolated --from "memtomem[all]==0.8.0" memtomem-server`. That
launch needs a copy of Python 3.12 that uv can find or download. If automatic downloads are disabled (`python-downloads = "never"` or `"manual"` in its
configuration) and you have only a newer version, uv reports `No interpreter
found for Python 3.12`: install Python 3.12 first, or install memtomem with
the Python you have (`uv tool install --python 3.13 'memtomem[all]'`, with your
version in place of `3.13`) and keep the `memtomem-server` commands above.

To install the bundled MCP server and nine skills, run `/plugin install memtomem@memtomem`. Prompt retrieval and write-time
indexing are a separate opt-in `/plugin install memtomem-automation@memtomem`.
Both manual commands differ from the plugin's pinned launch
command (`uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' memtomem-server`), so Claude Code
does not suppress the plugin's copy: installing the plugin on top of a manual entry can run
**two** servers against the same store, and `/mcp` shows which are connected.
The [Claude Code integration guide](integrations/claude-code.md) shows how to
check for the duplicate and which registration to keep.

### Project scope — commit a `.mcp.json`

For a team-shared setup, create a `.mcp.json` at the project root:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": [],
      "env": {"MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

Teammates see this server after approving Claude Code's workspace-trust
prompt on first use.

<a id="verify-connection"></a>
### Verify Claude Code

In Claude Code (or run `/memtomem:status` with the plugin):
```
Call the mem_status tool
```

---

## 2. Cursor

Create or edit the `~/.cursor/mcp.json` file:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

Restart Cursor after configuration.
<a id="verify-connection-1"></a>
### Verify Cursor

In Cursor's AI chat:
```
Call mem_status to check the memtomem connection status
```

---

## 3. Windsurf

Create or edit the `~/.codeium/windsurf/mcp_config.json` file:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

Restart Windsurf after configuration.

---

## 4. Claude Desktop

Edit the `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) file:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

Windows path: `%APPDATA%\Claude\claude_desktop_config.json`

Restart Claude Desktop after configuration.

---

## 5. Gemini CLI

> **Consumer transition upstream.** Google is transitioning individual users
> from Gemini CLI to Antigravity CLI (see [§9](#9-antigravity)). Gemini CLI
> stopped serving free/Pro/Ultra individual tiers on **2026-06-18**. Gemini
> Code Assist Standard/Enterprise licenses and paid Gemini or Gemini Enterprise
> Agent Platform API keys remain supported. New consumer setups should prefer
> the **Antigravity CLI (`agy`)** instructions in §9.

Create or edit the `~/.gemini/settings.json` file:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

Restart Gemini CLI after configuration.

---

## 6. Kimi Code

Kimi Code reads MCP servers from `~/.kimi-code/mcp.json` by default. If
`KIMI_CODE_HOME` is set, write `mcp.json` under that directory instead.
memtomem still treats the legacy `~/.kimi/mcp.json` and `KIMI_SHARE_DIR`
override as an install marker during upgrades and cleans them up on
uninstall, but registration status is decided from the current Kimi Code
home only, and new configuration is always written there.

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": [],
      "env": {"MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

You can also let `mm init` write the file:

```bash
mm init --mcp kimi
```

Restart Kimi Code after configuration.

> **Upgrading from memtomem 0.3.14:** that release fanned out user-scope
> agents and skills to the legacy `~/.kimi/agents/` and `~/.kimi/skills/`
> directories, which modern Kimi Code does not read and later memtomem
> versions no longer manage. Audit those legacy directories and remove the
> entries memtomem pushed — keep anything you authored by hand.

Kimi can load the repository's portable Agent Skills bundle without a native
plugin surface:

```bash
kimi --skills-dir /path/to/memtomem/packages/memtomem-kimi-skills/skills
```

The MCP registration and skill bundle are separate: keep exactly one
`memtomem` MCP entry. See the [Kimi Code integration guide](integrations/kimi-code.md)
and the [cross-runtime handoff guide](integrations/cross-runtime-handoff.md).

---

## 7. Codex CLI

### Option A: Install the memtomem plugin

The repository marketplace bundles the exact-pinned MCP server and nine Codex
skills:

```bash
codex plugin marketplace add /path/to/memtomem
codex plugin add memtomem@memtomem
```

Start a new thread after installation. See the [Codex integration guide](integrations/codex.md).

### Option B: Register only the MCP server

Codex CLI reads manually registered MCP servers from `~/.codex/config.toml` under the
`[mcp_servers.<id>]` section header — TOML, not JSON. Add a section for
memtomem:

```toml
[mcp_servers.memtomem]
command = "memtomem-server"
args = []
env = { MEMTOMEM_EXTRA_TOOLS = "mem_update_coverage" }
```

Restart Codex CLI after configuration.

A manual `[mcp_servers.memtomem]` section also takes precedence over the
plugin from Option A: with both present, only the manual entry's server runs
(name-keyed; measured on codex-cli 0.145.0), so it also needs the plugin's
`env = { MEMTOMEM_EXTRA_TOOLS = "mem_update_coverage" }` for the plugin's
`memtomem-harvest` skill to run outside `topic` mode. Registering the manual entry
under a different name instead would run both servers — see the
[Codex integration guide](integrations/codex.md) for details.

> memtomem is safe to call in parallel. codex-cli 0.146.0 accepts and
> boolean-type-checks `supports_parallel_tool_calls = true` alongside
> `command`/`args`, but the current official Codex config reference does not
> list that key or specify the default scheduling behavior. Treat it as a
> version-specific measured compatibility toggle and re-check it after Codex
> upgrades. Documented server-level knobs include `enabled`, `enabled_tools`,
> `disabled_tools`, `startup_timeout_sec`, and `tool_timeout_sec`; see the
> official [Codex config reference](https://learn.chatgpt.com/docs/config-file/config-reference).

<a id="verify-connection-2"></a>
### Verify Codex CLI

In Codex CLI:

```
Call mem_status to check the memtomem connection status
```

---

## 8. OpenCode

This page pins `opencode-memtomem@0.3.49`, the npm plugin built for this core
version (bundling core `0.8.0`). It becomes installable only after the release
workflow that its versioned `opencode-v*` tag starts has published it, and that happens
after the version bump merges, so a page read from `main` in between can name a
version npm does not serve yet. Before copying the configuration below, run
`npm view opencode-memtomem@0.3.49 version`: it prints the requested version
once npm serves it and fails while it does not; add the pin only once it
prints. An earlier published release follows its own release's docs, not this
page. Add the pinned plugin through OpenCode's plugin form —
`{"plugin": ["opencode-memtomem@0.3.49"]}` in `opencode.json`. The plugin
supplies an exact-pinned MCP server, nine commands, three read-only skills,
and conservative permissions. Upgrade any pin still on `0.1.3` or older:
those bundle pre-`0.3.14` cores, whose `mcp` dependency has no `<2` upper
bound, so they fail at import against `mcp` 2.x (#1978).

If you only need the MCP tools — without the plugin's bundled commands and
skills — configure the released MCP server directly instead:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "memtomem": {
      "type": "local",
      "command": ["uvx", "--python", "3.12", "--isolated", "--from", "memtomem[all]==0.8.0", "memtomem-server"],
      "enabled": true,
      "timeout": 60000,
      "environment": {"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

That launch needs a copy of Python 3.12 that uv can find or download, as the plugin's
does. If automatic downloads are disabled and you have only a newer
version, install Python 3.12 first, or install memtomem with the Python you
have (`uv tool install --python 3.13 'memtomem[all]'`, with your version in
place of `3.13`) and use `"command": ["memtomem-server"]`
([OpenCode guide](integrations/opencode.md#manual-mcp-alternative)).

See the [OpenCode integration guide](integrations/opencode.md) for precedence,
permission, platform, and development-install details.

---

## 9. Antigravity

The two Antigravity clients use **separate** MCP configuration files.
Register memtomem in the client you use.

- **Antigravity IDE** (the desktop app / VS Code fork) — configured through
  the Agent panel UI below.
- **Antigravity CLI** (`agy`, Google's terminal-native successor to Gemini
  CLI) — configured with `agy mcp add` or by editing
  `~/.gemini/config/mcp_config.json`; see
  [Antigravity CLI (`agy`)](#antigravity-cli-agy) below.

### Antigravity IDE

1. Click the `...` menu at the top of the Agent panel > **MCP Servers**
2. Click **Manage MCP Servers** at the top of the MCP Store
3. Select **View raw config** > `mcp_config.json` will open
4. Add the memtomem server configuration:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": []
    }
  }
}
```

> Antigravity does not support the `${workspaceFolder}` variable — use absolute paths.
> Restart the Agent session after changing settings.

> **Two MCP config locations inside Antigravity.** The steps above register
> memtomem with the **built-in Gemini agent**, which reads
> `~/.gemini/antigravity/mcp_config.json` (key `mcpServers`). VS Code-side
> integrations inside Antigravity — the MCP panel, Copilot Chat, Cline,
> Claude extension, etc. — read a separate file at
> `~/Library/Application Support/Antigravity/User/mcp.json` (key `servers`,
> VS Code's standard MCP schema). Antigravity does **not** inherit MCP
> entries from a sibling VS Code install; each fork keeps its own
> `Application Support/<AppName>/User/` directory. Register memtomem in
> whichever file matches the agent you plan to call it from — or both, if
> you use both.

### Antigravity CLI (`agy`)

The Antigravity CLI is a **separate** surface from the IDE above: it reads
MCP servers from `~/.gemini/config/mcp_config.json` (key `mcpServers`),
**not** the IDE's `~/.gemini/antigravity/mcp_config.json`. The quickest way
to register memtomem is to let `agy` write the entry:

```bash
agy mcp add -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage memtomem memtomem-server
```

Or create or edit that file yourself:

```json
{
  "mcpServers": {
    "memtomem": {
      "type": "stdio",
      "command": "memtomem-server",
      "args": [],
      "env": {"MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

An entry in the older `~/.gemini/antigravity-cli/mcp_config.json` is no
longer read — `agy` 1.4.7 loads no servers from that file — so move a
memtomem entry from there into `~/.gemini/config/mcp_config.json` (or
re-add it with `agy mcp add`). Run `agy mcp list` to confirm the CLI sees it.

Restart the `agy` session after editing. The CLI also reads your existing
`~/.gemini/GEMINI.md` context and can pull in Gemini/Claude plugins via
`agy plugin import`, so memory indexed with `mm ingest gemini-memory` keeps
working unchanged.

#### Install as a plugin

Instead of registering the server yourself, you can install the memtomem
plugin, which bundles an exact-pinned server and nine workflow skills:

```bash
agy plugin install https://github.com/memtomem/memtomem/tree/main/packages/memtomem-antigravity-plugin
```

agy starts a plugin's server in the plugin directory, so the plugin's server
starts at user scope (absolute paths for indexing). Its handoff, brief, harvest,
search, recall and remember workflows first bind that server to your repository
with `mem_project_bind`, which needs the repository's tier registered
(`mm mem init --scope project_local`). Without a registered tier, or outside a
Git repository, search and recall read user scope only and remember saves only
cross-project memories. The binding lasts until the server process restarts. Use one of the two, not both: a hand-registered `memtomem` entry
and the plugin's server (which agy names `memtomem_memtomem`) both run, and
with a relative storage path in your memtomem config they open different
stores — compare the DB path `mem_status` reports before removing either. See
the
[plugin README](https://github.com/memtomem/memtomem/blob/main/packages/memtomem-antigravity-plugin/README.md)
for requirements, updating and scope.

---

## 10. Verifying Your Connection

These verification methods work across all clients.

### Calling mem_status

Ask the AI:

```
Call the mem_status tool to show the current status
```

Expected response (abridged; `Embedding`, `Dimension`, `Watcher`, paths,
and counts vary by install):

```
memtomem Status
==============
Storage:   sqlite
DB path:   ~/.memtomem/memtomem.db
Embedding: none /
Dimension: 0
Top-K:     10
RRF k:     60
RRF weights: [1.0, 1.0]
BM25 candidates: 50
Dense candidates: 50
Watcher:   native

Runtime context
---------------
CWD:             ~/my-project
Project root:    ~/my-project
User sources:    4
  - ~/.memtomem/memories
  - Claude project memories (3 dirs)
  … (use `mm status --json` for full paths)
Project sources: 1
  - ~/my-project/.memtomem/memories.local

Index stats
-----------
Total chunks:  0
Source files:  0
...
```

Repeated provider roots are grouped in the human report and long source
lists are capped; `mm status --json` retains every absolute path. The full
report also includes an `Immutable fields` block (provider / model /
tokenizer / backend echoed back as a "what can't be changed at runtime"
reminder), and a `Warnings` block with stable schema keys
(`kind` / `fix` / `doc` / `stored` / `configured`) when an embedding-
dimension mismatch is detected. Run `mm status` from a terminal to see
the exact output your install produces.

You do not have to go looking for it: while a mismatch stands, every
`mem_search` whose dense leg was dropped says so in its own reply — on
every call, not just the first one in the session.

### From a terminal — `mm status`

To verify the installation before connecting an editor, run the same
check in a terminal.

```bash
mm status
```

`mm status` and `mem_status` run the same check and return identical
output. Use the CLI after `mm init` to verify setup before the first
request from your editor.

<a id="available-mcp-tools-96"></a>

### Available MCP Tools

The groups below are task groups for reading, not the category names that
`mem_do(action="help", params={"category": ...})` accepts; those are listed in
[`mem_do` actions by category](reference.md#mem_do-actions-by-category).

| Category | Tools |
|----------|-------|
| **Search** | `mem_search` (hybrid BM25+Dense+RRF, optional `as_of` for temporal-validity queries), `mem_recall` (date-range retrieval), `mem_expand` (context-window expansion) |
| **Browse** | `mem_list` (indexed sources), `mem_read` (chunk by UUID) |
| **CRUD** | `mem_add`, `mem_edit`, `mem_delete`, `mem_batch_add`, `mem_add_redaction_stats` |
| **Indexing** | `mem_index` (file/directory indexing, optional `auto_tag`) |
| **Meta** | `mem_do` (routes to all registered actions, supports aliases — including `schedule_register`, `schedule_list`, `schedule_run_now`, `schedule_delete` for cron jobs) |
| **Ask** | `mem_ask` (natural-language Q&A over indexed memories; optional `as_of`, `scope`), `mem_why` (why code is the way it is: memories, what their commits, pull requests and issues said, and matching Git history) |
| **Namespace** | `mem_ns_list`, `mem_ns_set`, `mem_ns_get`, `mem_ns_assign`, `mem_ns_update`, `mem_ns_rename`, `mem_ns_delete` |
| **Tags** | `mem_tag_list`, `mem_tag_rename`, `mem_tag_merge`, `mem_tag_delete`, `mem_auto_tag` |
| **Cross-ref** | `mem_link`, `mem_unlink`, `mem_related` |
| **Fetch** | `mem_fetch` (URL → markdown → index) |
| **Sessions** | `mem_session_start` (with optional `title`), `mem_session_end`, `mem_session_list`, `mem_project_bind` (pins a stdio server started outside the project to a registered project root) |
| **Working Memory** | `mem_scratch_set`, `mem_scratch_get`, `mem_scratch_promote` |
| **Procedures** | `mem_procedure_save`, `mem_procedure_list` |
| **Decisions** | `mem_decision_record` (one decision point: the available options, the agent’s recommendation, and the user’s choice; an individual tool only in `full` mode or when `MEMTOMEM_EXTRA_TOOLS` names it, otherwise `mem_do(action="decision_record", params={...})`) |
| **Multi-Agent** ([experimental](../../README.md#stability)) | `mem_agent_register`, `mem_agent_search`, `mem_agent_share` |
| **Consolidation** | `mem_consolidate`, `mem_consolidate_apply` |
| **Reflection** | `mem_reflect`, `mem_reflect_save` |
| **History** | `mem_search_history`, `mem_search_feedback`, `mem_search_suggest` |
| **Conflict** | `mem_conflict_check` |
| **Importance** | `mem_importance_scan` |
| **Entity** | `mem_entity_scan`, `mem_entity_search` (optional `scope`), `mem_entity_graph` (optional `scope`, `as_of`) |
| **Temporal** | `mem_timeline` (optional `scope`), `mem_activity` |
| **Policy** | `mem_policy_add`, `mem_policy_list`, `mem_policy_delete`, `mem_policy_run` |
| **Schedule** | `mem_schedule_register`, `mem_schedule_list`, `mem_schedule_run_now`, `mem_schedule_delete` (cron-driven compaction, decay, dead-link cleanup, dedup; also reachable as `mem_do` actions) |
| **Health** | `mem_watchdog`, `mem_cleanup_orphans`, `mem_verify_code` (whether the code that memories cite is still in the Git worktree; optional `scope`) |
| **Import** | `mem_import_notion`, `mem_import_obsidian` |
| **Maintenance** | `mem_dedup_scan`, `mem_dedup_merge`, `mem_dedup_remove`, `mem_decay_scan`, `mem_decay_expire`, `mem_update_coverage` (which commits the `harvest` workflow has reviewed for this project; exposed individually to plugin hosts through `MEMTOMEM_EXTRA_TOOLS`) |
| **Data** | `mem_export`, `mem_import` |
| **Config** | `mem_stats`, `mem_status`, `mem_config`\*, `mem_embedding_reset`\*, `mem_reset`\* |
| **Evaluation** | `mem_eval` |
| **Quality Lab** | `mem_quality_replay` (replay stored eval cases into a deterministic retrieval-quality report; promote/compare stay on `mm quality`) |
| **Context** | `mem_context_detect`, `mem_context_diff` — read only: which agent files and runtimes a project has, and how each runtime's copy compares with the canonical artifacts. Every context write (`init`, `generate`, `sync`, `pull`, migrate, transfer, versions) has no MCP tool; it runs from the CLI (`mm context`), and some also from the web UI. Parameters: [Context tool reference](reference.md#context-tool-parameters); workflow: [Context Gateway](context-gateway.md) |
| **Pinned Context** | `mem_pinned_list`, `mem_pinned_get`, `mem_pinned_set`, `mem_pinned_delete`, `mem_context_compose` |
| **Formation** | `mem_formation_scan`, `mem_candidate_propose`, `mem_candidate_list`, `mem_candidate_evidence`, `mem_candidate_review`, `mem_candidate_recover` |


\* Exposed as an individual tool only under `MEMTOMEM_TOOL_MODE=full`, or when `MEMTOMEM_EXTRA_TOOLS` names it. The actions stay reachable in `core` and `standard` mode through the dispatcher — `mem_do(action="config", params={...})`, `mem_do(action="embedding_reset", params={...})`, `mem_do(action="reset", params={...})` — and the CLI equivalents are `mm config`, `mm embedding-reset`, and `mm reset`.

> **Tool mode**: Set `MEMTOMEM_TOOL_MODE` to `core` (9 names, default), `standard` (39 names), or `full` (98 names) to control how many tools are exposed. In `core` mode, use `mem_do(action="...", params={...})` to access any non-core action. Fewer tools = less context usage for AI agents. `MEMTOMEM_EXTRA_TOOLS` names registered tools a deployment exposes individually on top of its mode (see [Configuration](configuration.md#tool-mode)).

`mem_candidate_propose(content, source, source_ref, idempotency_key)` lets an
external agent submit a review candidate without writing durable memory.
`content` must be non-empty and at most 2,000 characters; `source` and
`idempotency_key` are required. The content and source reference pass the
privacy scanner, accepted proposals remain pending for up to 30 days, and a
reused idempotency key returns the original proposal unless its content differs.

`mem_decision_record(decision_id, project, recorded_by, question, options, chosen, ...)`
records one decision point at the moment it happens, keeping the agent's judgement
(`recommended`, `agent_reason`) apart from the user's (`chosen`, `user_words`). The record
is an ordinary memory entry in the project's `project_local` tier under
`shared:<project>`: a `## Decision <decision_id>` heading and one JSON object in a `json`
code fence. `options`, `recommended`, `chosen` and `user_words` are stored exactly as
given; `question` (one line, at most 120 characters), `agent_reason` (at most 240) and
`refs` (at most 5) are the agent's own words and are refused when too long, never cut.
`decided_at` takes an ISO 8601 timestamp with a UTC offset and is stored in UTC to the
second. The tags are derived and the caller supplies none: `decision-record`,
`from-<recorded_by>`, and one of `decision-user-taken`, `decision-user-declined` or
`decision-user-norec`.

- **Refused before anything is written:** a value of the wrong type, an unpaired
  surrogate, a `project` that is not the slug of the server's project root (the root's
  directory name with each run of characters outside `[A-Za-z0-9._-]` turned into `-` and
  leading `-` trimmed), a server with no project context, a project whose
  `.memtomem/memories.local` is a link, a record over the 100,000-character entry limit,
  and a record that matches a privacy pattern. The scan covers the strings as they will
  be read back as well as the rendered entry, and the action has no `force_unsafe`.
- **Past that point the write is a keyed `mem_add`,** and its outcomes are that tool's:
  an error from it does not by itself say whether the entry was appended.
- **`decision_id` is required and is the write's idempotency key.** A repeat is handled as
  `mem_add` handles a repeated `idempotency_key`, in a ledger of this action's own, so a
  key used with `mem_add` and a `decision_id` never answer for each other. The key exists
  to make a lost response safe to retry; it is not uniqueness of records, and a changed
  decision is a new record with a new id.
- **A tag finds candidates, the file holds the record.** A chunk's tags are not always
  one entry's, and the indexed text is not always the file's text, so a reader that needs
  a value verbatim, or a count of decisions, parses the records from the day files. For a
  project slug long enough that the day file's name no longer declares its namespace
  ([ADR-0043](../adr/0043-rebuild-restores-namespace-from-day-file-name.md)), the record
  is still written and indexed under `shared:<project>`.
- The record follows ordinary entry eligibility and processing rules.

`mem_candidate_evidence(candidate_id, top_k)` answers the question a reviewer
cannot answer from the candidate text alone: does the store already say this,
or the opposite? It returns the nearest existing memories with a `dense_score`,
a token-`text_overlap` ratio, and an advisory `label` —
`restatement_candidate`, `potential_conflict`, or `related`. The labels
describe the *shape* of the similarity, not a verdict: same topic in different
words is equally consistent with a contradiction and with a paraphrase, so read
the excerpts. Nothing is decided or written; accept/reject stays with the
reviewer.

The comparison corpus is the indexed memories in the caller's scope — **not**
other pending candidates (a candidate's presentation does not depend on what
else is queued) and **not** pinned-context blocks (dense search cannot see
them). Superseded memories are returned with `currently_valid: false` rather
than filtered out, since an out-of-date neighbour is often the most
informative one.

Evidence never blocks review. The envelope's `status` is `available` (an empty
`neighbours` list then means nothing is close), `dense_disabled` (a bm25-only
store has no such signal at all), `dense_not_indexed` (chunks exist but none
carry a vector yet — right after an embedding reset, or mid first index),
`dimension_mismatch`, or `unavailable`. When the store can answer, `coverage`
reports `{"total", "with_dense"}` for the same project scope the search is
pinned to, so a thin result set from a partly-vectorised corpus is not mistaken
for an empty store. The CLI equivalent is
`mm review evidence <candidate-id>`, which pins the same project scope.

### STM Proxy Tools (optional, separate package)

The STM proxy is distributed as a separate package: **[memtomem-stm](https://github.com/memtomem/memtomem-stm)**. Once installed and configured, it exposes additional tools including `stm_proxy_stats`, `stm_proxy_select_chunks`, `stm_proxy_read_more`, `stm_proxy_cache_clear`, `stm_surfacing_feedback`, `stm_surfacing_stats`, and dynamically proxied upstream tools (`{prefix}__{tool}`). See the [memtomem-stm README](https://github.com/memtomem/memtomem-stm#readme) for full setup and tool reference.

---

## 11. Environment Variable Overrides

You can override settings for one client by adding environment variables to
the `env` block. This is an advanced, explicit override: these values win over
`config.d/` and `config.json`. For ordinary setup, leave settings out of the
block and manage them with `mm init`, `mm config`, or the Web UI.
`MEMTOMEM_EXTRA_TOOLS`, which the registrations above carry for clients that
run the `harvest` workflow, is a launch option rather than a setting, so it
stays.

The `env` block is also where unprefixed variables such as
`FASTEMBED_CACHE_PATH` or `HF_HUB_OFFLINE` belong: the server applies only
the `MEMTOMEM_*` keys of a `.env` file
([details](configuration.md#configuration-reference)).

> **List-typed settings must be JSON-encoded.** `MEMTOMEM_INDEXING__MEMORY_DIRS`
> is a list, so pass it as a JSON array literal string: `"[\"~/memories\"]"`
> — not a bare path. Passing a plain string will crash the MCP server on
> startup with a pydantic-settings parse error.

### Common Configuration Options

When this entry is for a client that runs memtomem's `harvest` workflow and
reads this JSON shape (a Claude Code project `.mcp.json`, Kimi Code,
Antigravity CLI), also keep `"MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"`
in its `env` block. Codex and OpenCode use their own formats, shown in
[Codex CLI](#7-codex-cli) and [OpenCode](#8-opencode).

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": [],
      "env": {
        "MEMTOMEM_INDEXING__MEMORY_DIRS": "[\"~/memories\"]",
        "MEMTOMEM_STORAGE__SQLITE_PATH": "~/.memtomem/memtomem.db",
        "MEMTOMEM_EMBEDDING__MODEL": "nomic-embed-text"
      }
    }
  }
}
```

### Changing the Embedding Model

The recommended Ollama embedding model is `nomic-embed-text` (768d). To use a different model, set `MEMTOMEM_EMBEDDING__MODEL` and `MEMTOMEM_EMBEDDING__DIMENSION` in the `env` block.

**Example: BGE-M3 (1024d)**

```bash
ollama pull bge-m3
```

When this entry is for a client that runs memtomem's `harvest` workflow and
reads this JSON shape (a Claude Code project `.mcp.json`, Kimi Code,
Antigravity CLI), also keep `"MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"`
in its `env` block. Codex and OpenCode use their own formats, shown in
[Codex CLI](#7-codex-cli) and [OpenCode](#8-opencode).

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "memtomem-server",
      "args": [],
      "env": {
        "MEMTOMEM_INDEXING__MEMORY_DIRS": "[\"~/memories\"]",
        "MEMTOMEM_EMBEDDING__MODEL": "bge-m3",
        "MEMTOMEM_EMBEDDING__DIMENSION": "1024"
      }
    }
  }
}
```

| Model | Dimension | Pull Command |
|-------|-----------|-------------|
| `nomic-embed-text` | 768 | `ollama pull nomic-embed-text` |
| `bge-m3` (multilingual) | 1024 | `ollama pull bge-m3` |

> The server default is `provider = "none"` (BM25 keyword-only, no
> embedding model). The models above are Ollama-specific choices; the
> wizard also exposes ONNX (`fastembed`) and OpenAI options.

> **Important**: `MEMTOMEM_EMBEDDING__DIMENSION` must match the model's output dimension. Mismatched values will cause indexing errors.

> **Security Note**: Instead of placing API keys directly in configuration files, it is recommended to use an OS keychain or environment variable management tool.

---

## 12. Network transports (advanced)

Every editor section above launches `memtomem-server` over **stdio** — the
MCP client spawns the server as a subprocess and talks to it on stdin/stdout.
That is the right transport for almost every setup; you don't need this
section unless you specifically want a long-running server an editor on a
different machine can connect to over the network.

`memtomem-server` also supports two MCP **network transports**:

| Transport | Flag | Notes |
|-----------|------|-------|
| Streamable HTTP | `--transport http` (alias for `streamable-http`) | Recommended for new deployments |
| Server-Sent Events | `--transport sse` | Older transport, kept for editors that haven't moved off SSE |

> **Trusted-network only — no first-party authentication.** Both network
> transports speak the MCP protocol with **no built-in authentication**, and
> memtomem ships none of its own by design (the stance and the rejected
> static-token option are recorded in
> [ADR-0029](../adr/0029-mcp-network-transport-auth-stance.md); see also the
> [SECURITY.md](https://github.com/memtomem/memtomem/blob/main/SECURITY.md)
> MCP-transport section). Bind to loopback (`127.0.0.1`) and put an
> authenticated reverse proxy in front before exposing publicly — see
> [Authenticated reverse proxy](#authenticated-reverse-proxy-required-for-public-exposure)
> below. Do not expose them on the public internet without that layer.

### Quick start — Streamable HTTP on loopback

```bash
memtomem-server \
  --transport http \
  --host 127.0.0.1 \
  --port 8000 \
  --url http://127.0.0.1:8000/mcp
```

The server prints the internal and public URLs at startup and waits for
client connections. Stop it with `Ctrl+C`.

### Behind a reverse proxy

`--url` is the **public endpoint your MCP client connects to**, and the
URL path is also used as the server's internal endpoint path. Forward the
public path unchanged to the internal listener:

```bash
memtomem-server \
  --transport http \
  --host 127.0.0.1 \
  --port 8000 \
  --url https://mcp.example.com/mcp
```

For SSE, the URL path is split into a mount point plus the SSE endpoint
(`https://mcp.example.com/memtomem/events` → mount `/memtomem`, endpoint
`/events`).

### Authenticated reverse proxy (required for public exposure)

`memtomem-server` ships **no first-party MCP authentication** — once a
network transport is reachable by an untrusted client, it grants full LTM
read plus file-touching tool access with no credential check (stance:
[ADR-0029](../adr/0029-mcp-network-transport-auth-stance.md)). Anything
beyond a trusted LAN therefore needs an authenticating reverse proxy that
**terminates TLS and rejects unauthenticated requests** before they reach
the loopback listener.

The recipe below uses nginx HTTP Basic auth in front of a loopback-bound
server. Keep the server on `127.0.0.1` and pair it with a public `--url` so
its DNS-rebinding allow-lists match the forwarded `Host` / `Origin`:

```bash
# 1. Create a credential (repeat without -c to add more users)
htpasswd -c /etc/nginx/memtomem.htpasswd alice

# 2. Run the server bound to loopback, named by its PUBLIC url
memtomem-server \
  --transport http \
  --host 127.0.0.1 \
  --port 8000 \
  --url https://mcp.example.com/mcp
```

```nginx
# /etc/nginx/sites-available/memtomem-mcp
server {
    listen 443 ssl;
    server_name mcp.example.com;

    ssl_certificate     /etc/letsencrypt/live/mcp.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/mcp.example.com/privkey.pem;

    # The auth gate memtomem does not provide itself.
    auth_basic           "memtomem MCP";
    auth_basic_user_file /etc/nginx/memtomem.htpasswd;

    location /mcp {
        proxy_pass         http://127.0.0.1:8000/mcp;
        proxy_http_version 1.1;

        # Forward the public host so it matches the server's --url-derived
        # Host/Origin allow-lists (the loopback listener still validates them).
        proxy_set_header   Host              $host;
        proxy_set_header   X-Forwarded-For   $remote_addr;
        proxy_set_header   X-Forwarded-Proto $scheme;

        # nginx has already enforced auth_basic above; strip the credential so
        # it is never forwarded to the unauthenticated backend (or its logs).
        proxy_set_header   Authorization     "";

        # Streamable HTTP and SSE hold long-lived connections — disable
        # response buffering and raise the idle timeout so the proxy does not
        # cut the stream with a premature 504.
        proxy_buffering    off;
        proxy_read_timeout 1h;
    }
}
```

Your MCP client connects to `https://mcp.example.com/mcp` and must send the
matching credential. Prefer an `Authorization: Basic <base64>` header if your
client supports custom MCP headers. Some clients only accept credentials in
the URL (`https://alice:<password>@mcp.example.com/mcp`) — avoid that where you
can: URL userinfo leaks easily into shell history, config files, and client /
proxy logs. If it is your only option, use a dedicated, low-privilege,
rotatable credential rather than a shared one.

> **A static Bearer token is not an upgrade.** Gating the same proxy on a
> shared `Authorization: Bearer <token>` (via nginx `map` / `if`, or an
> `auth_request` subrequest to your own authz service) is also fine, but a
> shared static token has no per-client identity, revocation, or expiry — a
> leak means full read + write access until you rotate it and restart. For this
> reason, memtomem does **not** include a built-in token (ADR-0029).
> Configure authentication at the proxy.

> **Do not pair this with `--disable-dns-rebinding-protection` unless the
> proxy validates `Origin` itself.** Disabling the built-in Host/Origin
> check removes memtomem's last defense if a request ever reaches the
> listener without passing through the proxy.

### DNS rebinding protection

By default, `memtomem-server` validates the `Host` and `Origin` headers
on every request and returns 421 / 403 on a mismatch. This blocks
DNS-rebinding attacks against the local listener.

The `Host` and `Origin` allow-lists are seeded **asymmetrically**:

- **`Host` allow-list** auto-includes loopback variants (`127.0.0.1` /
  `localhost` / `[::1]`, each in bare and `:*` port-wildcard form), the
  hostname from `--url` (bare and `:*` form), the explicit `--host` value
  when it isn't a wildcard, plus any `--allowed-host` values you pass.
- **`Origin` allow-list** auto-includes **only** the scheme+host+port
  derived from `--url` (e.g. `--url https://mcp.example.com/mcp` →
  `https://mcp.example.com`), plus any `--allowed-origin` values you
  pass. Loopback Origins are **not** auto-allowed: a browser-style
  client sending `Origin: http://127.0.0.1:<port>` against a server
  configured with a non-loopback `--url` will be rejected. Pass
  `--allowed-origin http://127.0.0.1:<port>` (or `--allowed-origin
  http://localhost:*`) to test the internal listener from a browser.

- `--allowed-host VALUE` — extra `Host` header to accept. Repeatable.
  Matching is **exact** unless the value ends in `:*` (port wildcard);
  most clients send `Host: <hostname>:<port>`, so for non-default ports
  pass either `<hostname>:*` or the exact `<hostname>:<port>`.
- `--allowed-origin VALUE` — extra `Origin` header to accept. Repeatable.
  Same matching rules — typical browser-style Origins look like
  `http://<hostname>:<port>`, so use `<scheme>://<hostname>:*` or the
  full `<scheme>://<hostname>:<port>`.
- `--disable-dns-rebinding-protection` — turn the check off entirely.
  **Only safe behind an authenticated reverse proxy** that already
  validates the request origin.

> **`--host 0.0.0.0` binds on all interfaces but does not auto-allow them.**
> If you bind to `0.0.0.0` without passing a `--url` whose hostname
> matches how clients reach you, the allow-list stays loopback-only
> and LAN clients are rejected (HTTP 421 / 403). The simplest fix is
> to pass `--url http://<reachable-host>:<port>/mcp` — `memtomem-server`
> derives both port-wildcard (`<reachable-host>:*`) and exact
> (`<reachable-host>:<port>`) entries from that URL and adds the matching
> `Origin`. **Advanced:** if you must keep a loopback `--url`, pass both
> `--allowed-host <reachable-host>:*` **and**
> `--allowed-origin http://<reachable-host>:<port>` — a bare
> `--allowed-host <reachable-host>` does **not** match `Host:
> <reachable-host>:<port>` (the SDK only treats `:*`-suffixed values as
> port wildcards) and Origin-bearing clients are blocked separately.

### Episodic sessions are shared by everyone on one server

`mem_session_start` / `mem_session_end` (`mem_do(action="session_start")` in
the default tool mode) bind **one active session per server process** over
stdio and `--transport http`. Over stdio that never shows: your editor spawns
its own `memtomem-server`, so the slot is yours alone. On a shared
`--transport http` server it shows in two ways:

- A second client's `session_start` **auto-ends** the first client's session
  and takes the slot — agents do not stack.
- While any session is active, it is ambient for **every** client on that
  server. `mem_add` files its chunks under the session's namespace, `mem_index`
  binds sources the store has never seen to it, both record its session id as
  provenance, and a `mem_search` with no explicit `namespace=` falls back to it
  as the search scope — including for a client that never touched a session
  tool.

So an open session makes the server single-tenant in practice. Either keep
`--transport http` to one client while sessions are in use, or name the scope
explicitly on each call (`namespace=` on `mem_add` / `mem_search`, `agent_id=`
on `mem_do(action="agent_search")` and `mem_do(action="context_compose")`) —
an explicit value always wins over the ambient one.

`--transport sse` is the exception: the SDK enters the server lifespan once per
SSE connection, so each client gets its own session slot. That falls out of how
the transport is served, not from a guarantee memtomem makes — do not carry the
assumption over to `http`.

This is not a per-connection fix waiting to happen. MCP's 2026-07-28 revision
is single-exchange: the server builds a fresh connection per request and issues
no `Mcp-Session-Id`, so there is no connection identity left to scope an
episodic session to. Isolating sessions on that transport would need an
explicit application-level identity — a session handle passed on every call, or
equivalent — which memtomem does not have today.

### One server at a time

`memtomem-server` takes a pid lock per store (keyed by its database path)
regardless of transport. Against one store, run **either** the stdio server
(spawned by your editor) **or** a network server, not both — a second launch logs a warning about concurrent writes
and leaves the primary server's pid file in place. If you need both MCP
and Web UI access concurrently, see the [Concurrent MCP + Web server]
section in the reference guide.

When two live server processes have the **same store** open, `mem_status`
and `mm status` add a warning with `kind: concurrent_server_writers`
listing both pids. Two readings, both real:

- **Multiple editor sessions are open.** One MCP server per session is
  normal — several Claude Code windows against one user store will show
  this warning, and no action is needed. On macOS and Linux the sessions
  can instead be served by one process: see
  [Share one server between sessions](shared-daemon.md), an opt-in option.
  Sessions that joined one shared daemon do not raise the warning; a
  session beside them that did not join does, in all of them.
- **One client has two memtomem registrations** (e.g. a manual
  `claude mcp add` entry *and* the plugin — see the client sections
  above). With a single editor session open, this is the likely cause:
  keep exactly one registration and restart the client.

The warning may carry an extra `same_parent: true` field when every
registered server recorded the same parent PID — an observation that the
processes were launched by one parent, which makes the
duplicate-registration reading more likely (it is not proof; one editor
parent can also legitimately spawn several workspace servers). The signal
counts `memtomem-server` processes that have opened storage. A running
`mm web` also registers, but it is not counted as a server: when it has the
store open beside two or more servers, the warning names its pid separately,
and beside a single server there is no warning. Ad-hoc sqlite consumers are
not registered and stay invisible to it.

[Concurrent MCP + Web server]: reference/operations.md#concurrent-mcp--web-server

---

## Keep manual MCP and plugin skills

An existing manual MCP registration can supply tools while the host plugin supplies
workflow skills. Installing a static plugin bundle cannot prompt for this choice.
Use the coexistence diagnostic before starting a new client session. When each
host's check can see a duplicate differs:

- **Claude Code:** run it from the project root. It reads that directory's
  project and local registrations, and settings in a parent project make the
  inspection incomplete. Before the plugin is installed it compares your
  registrations with the launch its own release bundles, so repeat it after
  installing.
- **Antigravity CLI and Codex CLI:** run it after installing the plugin and
  before starting a new session or thread. These checks compare manual entries
  with the bundled server of an installed, enabled plugin. Before installation
  there is nothing to compare them with, so a complete inspection with one usable
  manual registration passes (`0`), and that registration and the plugin's
  server can both start once the plugin is installed and enabled. For Codex,
  only a manual entry named `memtomem` takes precedence over the plugin's
  server; under any other name both can start.

The `--mcp-client`, `--reconcile` and `--apply` options below need memtomem
0.7.1 or later (`mm --version`). Without `mm` on your `PATH`, as in a uvx-only
setup, run each command as `uvx --from 'memtomem==0.8.0' mm doctor …`:

```bash
mm doctor --mcp-client claude
mm doctor --mcp-client agy
mm doctor --mcp-client codex
```

`--claude-mcp` remains an alias for the Claude check. Diagnostics and reconciliation
previews are read-only, never run configured MCP commands, and omit launch arguments
and environment values from output. Add `--json` for automation. Exit codes describe
the inspected configuration: `0` pass, `1` duplicate risk, `2` incomplete inspection.
A preview can therefore exit `1` even when it proposes a valid repair.

Choose which registration supplies tools, preview the affected path, then apply:

```bash
# Keep the manual registration and all plugin skills:
mm doctor --mcp-client agy --reconcile keep-manual
mm doctor --mcp-client agy --reconcile keep-manual --apply

# Alternatively, keep the plugin's bundled server:
mm doctor --mcp-client agy --reconcile keep-plugin
mm doctor --mcp-client agy --reconcile keep-plugin --apply
```

Replace `agy` with `claude` or `codex` as needed.

For Claude, close all Claude sessions before applying an edit: a running session
can restore stale settings. A `keep-plugin` preview targeting the project's
`.mcp.json` warns that the file may be tracked and shared with teammates. Use
Claude's `/mcp` controls for a local-only change instead.

| Client | `keep-manual` | `keep-plugin` |
| --- | --- | --- |
| Claude Code | Removes only `mcpServers.memtomem` from the enabled plugin cache's `.mcp.json`. An already omitted/empty config or project-disabled plugin server is a no-op. | Removes the single manual entry at its detected user, project, or local scope. |
| Antigravity CLI | Removes only `mcpServers.memtomem` from the installed plugin's `mcp_config.json`, suppressing `memtomem_memtomem`. | Removes the manual entry from `~/.gemini/config/mcp_config.json`. |
| Codex CLI | A manual entry named `memtomem` already takes precedence: no edit. An alias requires suppressing the installed plugin's bundled entry. | Removes the manual table from `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`). |

An apply operation backs up the exact original bytes beside the changed file as
`<filename>.mm-backup-*` with private permissions, replaces one file atomically, and
runs the diagnostic again. Other server entries, settings, plugin skills and memory
data are retained. The output identifies the backup for manual restoration, including
a backup retained when replacement fails. Backups
can contain credentials; retain their private permissions.

Plugin-cache edits affect every session using that installation. **Updating or
reinstalling the plugin can restore its bundled MCP entry**; rerun the diagnostic
and reconciliation afterward. To switch back from skills-only to `keep-plugin`,
restore the bundled config from its backup or reinstall the plugin first. A disabled
bundled server must also be re-enabled before removing the manual connection.

Missing, disabled, pending-approval or unclassifiable manual connections cannot
justify skills-only mode. Malformed configs, multiple/shadowed manual registrations,
multiple plugins, managed policies and unsupported config layouts need manual review;
no automatic edit is made. Inventory warnings also make inspection incomplete because
they can indicate a partial plugin catalog. Duplicate JSON keys are refused rather
than silently discarded when rewriting a file.

Antigravity plugins must resolve beneath `~/.gemini/config/plugins/`; project and
shared source directories, including Git worktrees inside that install directory,
require manual review. Claude plugins installed from a local directory marketplace
(when `claude plugin list --json` reports `readFromFolder` or `known_marketplaces.json`
records a `directory` source) are loaded from that source directory rather than the
plugin cache, so `mm doctor` reports an incomplete inspection (`2`) and refuses
reconciliation rather than editing the cache or source checkout. A valid Antigravity manifest may omit `name` when its directory
is named `memtomem`. Codex project/profile layers and
memtomem plugin policy beyond boolean `enabled` are reported as incomplete. This
includes [plugin-scoped MCP server policies](https://developers.openai.com/plugins/build/plugins#configure-installed-server-policy)
that can override bundled server enablement. With custom `CODEX_HOME`, the default
home config is not treated as a project layer; ancestor inspection stops at the Git root.
Server entries with `enabled_tools` or `disabled_tools` also require manual review;
the diagnostic cannot infer a usable connection from the launch command alone.
Use `codex mcp remove memtomem` for a TOML layout the reconciler cannot safely preserve.
Symlinked edit targets or parent directories are refused (including paths through
`/tmp` on macOS; use the physical `/private/tmp` path). Changed files are identified
by path and must be inspected again before apply.

For Claude, a valid manual registration with an omitted/empty plugin MCP config now
passes `mm doctor --claude-mcp`, and `mm init --mcp claude` / `--mcp json` reuses it.
Restart the host after any change and check `/mcp` for the actual connections. These
checks predict configuration behavior; they do not prove process count or store identity.

## Troubleshooting

### Tools don't appear in my editor

1. **Restart your editor** after changing MCP configuration
2. Check your config names a server entry point — `memtomem-server`, or
   `memtomem` **with the `serve` argument**. A bare `memtomem` with no
   subcommand gives the client the CLI's help text and a process that exits
3. Verify the install is reachable: `mm --version` (or `uvx --from memtomem mm --version` for uvx-only setups) — side-effect-free
4. From inside the editor, ask it to call the `mem_status` tool — a successful response confirms the MCP handshake reached the server

> Running `uvx --python 3.12 --isolated --from "memtomem[all]==0.8.0" memtomem-server`
> bare in a terminal prints
> a setup hint (MCP client configuration plus the network-transport
> examples from §12) and exits — it is **not** a "does it serve?" smoke
> test because no MCP client is connected. To test stdio, configure your
> editor and call `mem_status` from there; to test a network transport,
> start the server with `--transport http|sse` and connect a client.

### "Connection refused" or timeout

1. Check that Ollama is running: `ollama list`
2. For source installs, verify the `--directory` path is correct
3. Check for port conflicts if using SSE transport

### Embedding mismatch warning

Your database was created with a different embedding model than your current config.
```bash
mm embedding-reset                          # check status
mm embedding-reset --mode apply-current     # reset to current model
mm index --force ~/notes                    # re-embed (--force is required)
```

`--force` is not optional here. The reset drops the vectors but leaves the
chunk rows and their content hashes, so a plain `mm index` matches every one
of them, reports `unchanged`, and writes nothing — a store that answers on
BM25 alone with no error to show for it.

### Two servers writing the same store

`mm status` (or the `mem_status` tool) shows a `concurrent_server_writers`
warning. See [One server at a time](#one-server-at-a-time) for the two
readings. If you have only one editor session open, one client almost
certainly has two memtomem registrations — for Claude Code, the
[plugin setup section](integrations/claude-code.md#option-a-install-the-safe-base-plugin)
walks through resolving a manual + plugin pair; for other clients, check
each config location listed in that client's section above and keep
exactly one entry, then restart the client.

---

## Next Steps

- [Getting Started](getting-started.md) — Setup wizard and first use
- [Reference](reference.md) — Complete feature reference
