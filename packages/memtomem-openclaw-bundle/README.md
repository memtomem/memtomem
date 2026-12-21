# memtomem for OpenClaw

An OpenClaw plugin bundle that gives an OpenClaw agent memtomem's long-term memory:
the memtomem MCP server and six skills (search, recall, remember, index, status,
setup) over one local Markdown-first store, the same store Claude Code, Codex CLI
and Hermes use when they run memtomem.

This is a **bundle**, not a memory plugin. It adds tools and skills; it does not
take `plugins.slots.memory`, so OpenClaw's own memory (`memory-core`) keeps working
beside it. OpenClaw reads it as a Codex-format bundle (`.codex-plugin/plugin.json`).

## Requirements

- OpenClaw. Tested with OpenClaw 2026.11.3. The server environment and the server
  replacement described below were observed on OpenClaw 2026.12.14.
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
  it would find is normally `~/.env`). On macOS with OpenClaw 2026.12.14 and a Gateway
  run in the foreground and restarted after each configuration change, the server got
  `HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM` and `USER` from the Gateway, the bundle's
  own `env`, and `__CF_USER_TEXT_ENCODING`, which also appeared in a test process
  started with an empty environment. `PATH` was the Gateway's with Node's directory,
  `/usr/bin` and `/bin` put in front. Three variables set for the Gateway, one of them a
  `MEMTOMEM_*` variable, did not reach it, so do not rely on `MEMTOMEM_*` variables set
  for the Gateway. A server you add to OpenClaw's own `mcp.servers` got the same
  variables, with its entry's `env`.
  With no memtomem configuration the server uses its defaults: BM25 search and the
  store under `~/.memtomem`.
- **Tools**, registered as `memtomem__<tool>`: `mem_search`, `mem_recall`,
  `mem_read`, `mem_list`, `mem_status`, `mem_stats`, `mem_add`, `mem_index`,
  `mem_do`, and `mem_update_coverage`. `mem_add`, `mem_index` and `mem_do` change
  the store; `mem_do` reaches every other memtomem action.
- **Skills** `memtomem-search`, `memtomem-recall`, `memtomem-remember`,
  `memtomem-index`, `memtomem-status` and `memtomem-setup`. They are the skills of
  memtomem's user-scope render: the bundle's server runs in the plugin's directory,
  outside your project, so they never initialize or register project memory tiers,
  and `memtomem-setup` asks for an absolute notes directory. A server you add to
  OpenClaw's `mcp.servers` instead (see Korean keyword search) started in the
  Gateway's working directory, on the same macOS foreground Gateway; a Gateway run as
  a service was not tested.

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
Korean-capable server next to it does not fix that.

Add your own server to OpenClaw's `mcp.servers` under this bundle's server name,
`memtomem`, launched with `memtomem[onnx,korean]`. On macOS with OpenClaw 2026.12.14,
a Gateway run in the foreground and restarted after the change then started that server
in place of this bundle's, and the bundle's skills stayed enabled. A Gateway run as a
service was not tested. Its tools keep the names `memtomem__*`, so they still match a
deny rule from [Messaging and group agents](#messaging-and-group-agents). The same entry
named `memtomem-ko` started both servers under the default tool policy. See
[Korean keyword search with agent plugins](https://github.com/memtomem/memtomem/blob/main/docs/guides/korean-keyword-search.md)
for the command and the repair.

On the same setup, a top-level `tools.deny: ["memtomem__*"]` beside a server under
another name kept this bundle's server from starting while its skills stayed enabled. It
is not the recommended way: a top-level deny applies to every agent, and the tools of your
server are then named after its own name (`memtomem-ko__*`), which a messaging-agent deny
rule must also name. The same rule set per agent was not tested.

## Uninstall

```bash
openclaw plugins uninstall memtomem
```

It asks for confirmation (`--force` skips the question, which a non-interactive run
needs). Uninstalling removes the bundle's settings, install record and directory, not
your memories: the store under `~/.memtomem` and your notes directories stay.

A server you added to OpenClaw's `mcp.servers` (see Korean keyword search) is not part of
the bundle. On macOS with OpenClaw 2026.12.14 and a foreground Gateway, `openclaw mcp list`
still listed `memtomem` after the uninstall, and after a Gateway restart the next agent turn
still launched that server. To remove your own entry as well, run the command below, then
restart the Gateway:

```bash
openclaw mcp unset memtomem
```

## License and security

Apache-2.0 ([LICENSE](LICENSE)). Report vulnerabilities as described in
[SECURITY.md](SECURITY.md).
