# memtomem for OpenClaw

An OpenClaw plugin bundle that gives an OpenClaw agent memtomem's long-term memory:
the memtomem MCP server and six skills (search, recall, remember, index, status,
setup) over one local Markdown-first store, the same store Claude Code, Codex CLI
and Hermes use when they run memtomem.

This is a **bundle**, not a memory plugin. It adds tools and skills; it does not
take `plugins.slots.memory`, so OpenClaw's own memory (`memory-core`) keeps working
beside it. OpenClaw reads it as a Codex-format bundle (`.codex-plugin/plugin.json`).

## Requirements

- OpenClaw. Tested with OpenClaw 2026.11.3.
- [uv](https://docs.astral.sh/uv/): the bundle starts the server with `uvx`, which
  downloads Python 3.12 and the pinned memtomem release on first use. `uvx` must be
  on the **Gateway's** `PATH`; a Gateway run as a service (systemd, launchd) often
  has a shorter `PATH` than your shell, and the server then fails with
  `spawn uvx ENOENT`.

## Install

From a checkout of this repository:

```bash
openclaw plugins install --force --accept-capabilities ./packages/memtomem-openclaw-bundle
```

`--force` confirms an install from a local path, which is outside ClawHub review.
`--accept-capabilities` gives the consent OpenClaw asks for before it installs a
bundle that starts an MCP server; without it the install stops and installs nothing.
The bundle takes effect at the next Gateway start.

Check it:

```bash
openclaw plugins inspect memtomem   # Format: bundle, Bundle format: codex
openclaw skills list                # memtomem-search, memtomem-recall, …
```

## What it adds

- **MCP server `memtomem`**, started by OpenClaw in the plugin's directory with
  `PYTHON_DOTENV_DISABLED=1`, so the server does not read a `.env` file (the one
  it would find is normally `~/.env`). A stdio MCP server gets only `HOME`,
  `LOGNAME`, `PATH`, `SHELL`, `TERM` and `USER` from the Gateway, plus its own
  `env` (measured on OpenClaw 2026.11.3, see "Korean keyword search" below), so
  `MEMTOMEM_*` variables set for the Gateway do not reach the server.
  With no memtomem configuration the server uses its defaults: BM25 search and the
  store under `~/.memtomem`.
- **Tools**, registered as `memtomem__<tool>`: `mem_search`, `mem_recall`,
  `mem_read`, `mem_list`, `mem_status`, `mem_stats`, `mem_add`, `mem_index`,
  `mem_do`, and `mem_update_coverage`. `mem_add`, `mem_index` and `mem_do` change
  the store; `mem_do` reaches every other memtomem action.
- **Skills** `memtomem-search`, `memtomem-recall`, `memtomem-remember`,
  `memtomem-index`, `memtomem-status` and `memtomem-setup`. They are the skills of
  memtomem's user-scope render: the server runs outside your project, so they
  never initialize or register project memory tiers, and `memtomem-setup` asks
  for an absolute notes directory.

## Korean keyword search

This bundle starts memtomem with the `onnx` extra only, not the `korean` one, so its
server has no Kiwi morphological tokenizer. If your store is set to
`search.tokenizer: kiwipiepy` (the `mm init` Korean-optimized preset sets it), this server
falls back to `unicode61` and keeps indexing. One keyword index then holds two token forms,
and a Korean query with a particle or an ending, such as `예산을` or `결정했다`, misses the
notes that were indexed the other way. `mem_status` reports a `tokenizer_fallback` warning
when this happens.

OpenClaw merges MCP servers by name: an entry in OpenClaw's own `mcp.servers` replaces a
bundle server with the same name. Measured on OpenClaw 2026.11.3 (847611d) on Linux:

- A user server named `memtomem` replaces the bundle's server. The Gateway starts one
  server, named `memtomem`, with the user entry's command, arguments, `env` and `cwd`;
  the bundle's server does not start, and the bundle's skills stay enabled.
- A user server with another name, for example `memtomem-korean`, runs beside the
  bundle's server: the Gateway starts both `memtomem` and `memtomem-korean`.
- To run only the user server when it has another name, set
  `mcp.servers.memtomem.enabled: false`. The bundle's server is skipped and its skills
  stay enabled: `openclaw skills list` still lists all six, and
  `openclaw plugins inspect memtomem` still reports the bundle as enabled.
- A stdio server gets only `HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM` and `USER` from the
  Gateway plus its own `env`; `MEMTOMEM_*` variables set for the Gateway do not reach it.
  Its working directory is its `cwd`, or the Gateway's working directory when `cwd` is
  unset. The bundle's own server runs in the plugin directory.

Give the server the `korean` extra by adding it under the same name, which replaces the
bundle's server, with the rest of the bundle's environment:

```json
{
  "mcp": {
    "servers": {
      "memtomem": {
        "command": "uvx",
        "args": ["--python", "3.12", "--from", "memtomem[onnx,korean]==0.7.17", "memtomem-server"],
        "env": {
          "MEMTOMEM_TOOL_MODE": "core",
          "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage",
          "ORT_DISABLE_TELEMETRY": "1",
          "PYTHON_DOTENV_DISABLED": "1"
        },
        "cwd": "/absolute/path/outside/your/projects"
      }
    }
  }
}
```

Without `cwd` the server starts in the Gateway's working directory, so a project
registered there gets project scope. Point `cwd` at a directory outside your projects to
keep the user scope the bundle runs at.

Then repair the index. Give the `korean` extra to every memtomem process that opens this
store, including the ones you only search from, and restart them. Ask memtomem status:
`search.tokenizer` should read `kiwipiepy`, with neither a `tokenizer_fallback` nor a
`tokenizer_switch_pending` warning. Rebuild the keyword index through the server with
`mem_do(action="config", params={"key": "search.tokenizer", "value": "kiwipiepy"})`; it
rebuilds even when the value is already `kiwipiepy`. See
[Korean keyword search](https://github.com/memtomem/memtomem/blob/main/docs/guides/korean-keyword-search.md)
for the host notes.

## Messaging and group agents

OpenClaw's
[tool-policy documentation](https://github.com/openclaw/openclaw/blob/847611d/docs/gateway/config-tools/tool-policy.md)
says its `coding` and `messaging` tool profiles
include configured MCP tools by default. In a messaging channel or group chat, anyone
who can message the agent could then have it search and read your memtomem store, not
only write to it. Keep the memtomem tools away from those agents with a deny rule in
OpenClaw's tool policy:

```json5
{
  agents: {
    entries: {
      "family-chat": { tools: { deny: ["memtomem__*"] } },
    },
  },
}
```

`openclaw config validate` accepts this rule. That the rule then keeps the tools out of
the agent's turns is OpenClaw's documented behavior, which memtomem has not yet tested
in an agent turn. Per the same documentation, `tools.deny` at the top level applies to
every agent, and `"bundle-mcp"` in a deny list blocks every MCP server, not only
memtomem. The setting is yours to change: remove the rule for an agent that only you
talk to.

## Korean keyword search

This bundle starts memtomem without the `korean` extra. If your store uses the
Korean-optimized preset (`search.tokenizer: kiwipiepy`), the server it starts falls
back to another tokenizer and Korean keyword search can miss notes. Running your own
Korean-capable server next to it does not fix that. See
[Korean keyword search with agent plugins](https://github.com/memtomem/memtomem/blob/main/docs/guides/korean-keyword-search.md) for the repair.

## Uninstall

```bash
openclaw plugins uninstall memtomem
```

It asks for confirmation (`--force` skips the question, which a non-interactive run
needs). Uninstalling removes the bundle's settings, install record and directory, not
your memories: the store under `~/.memtomem` and your notes directories stay.

## License and security

Apache-2.0 ([LICENSE](LICENSE)). Report vulnerabilities as described in
[SECURITY.md](SECURITY.md).
