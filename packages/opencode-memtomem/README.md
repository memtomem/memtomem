# opencode-memtomem

Project memory for OpenCode 1.17.18 through the current v1 line, backed by an
exact-pinned local memtomem MCP server: `/memtomem-handoff` saves a checkpoint
when a session ends and loads it back with `resume`, `/memtomem-brief` compiles
the project context and the open handoff IDs when the next session starts, and
`/memtomem-harvest` turns finished work and recent commits into durable
memories (see [Project workflows](../../docs/guides/project-workflows.md)). The
plugin also adds commands for search, recall, status, explicit saves, indexing,
and setup, plus three read-only skills. It is configuration-only: no event hooks,
no automatic indexing.

## Install

This page pins `opencode-memtomem@0.3.47`, the npm release built for this
core version (bundling core `0.7.17`). It becomes installable only after the
release workflow that its versioned `opencode-v*` tag starts has published it, and that
happens after the version bump merges, so a page read from `main` in between
can name a version npm does not serve yet. Before copying the configuration
below, run `npm view opencode-memtomem@0.3.47 version`: it prints the requested
version once npm serves it and fails while it does not; add the pin only once
it prints. An earlier published release follows its own release's docs, not
this page.

Do not use an `opencode plugin add` command; OpenCode loads npm plugins from
the singular `plugin` array in `opencode.json`:

```json
{"plugin": ["opencode-memtomem@0.3.47"]}
```

Upgrade if your pin is still `0.1.3` or older: those bundle pre-`0.3.14`
cores, whose `mcp` dependency has no `<2` upper bound, so a fresh resolve
picks up `mcp` 2.x and fails at import (#1978).

Upgrade if your pin is `0.3.3` or older and your memtomem configuration selects
an ONNX embedding provider, such as the E5 CPU profile: those releases start the
server without the ONNX dependencies (#2453). The plugin never replaces an
`mcp.memtomem` entry you already define, so a hand-written entry keeps its own
launch command — update or remove it to use the plugin's.

Restart OpenCode, then run `/memtomem-status` or `/memtomem-search topic`.
`uvx` must be available on `PATH`; the plugin starts the exact-pinned
`memtomem[onnx]==0.7.17` runtime on demand. For development from this repository,
point the same `plugin` array at `packages/opencode-memtomem/dist/server.js`.

If you only need the MCP tools — without the bundled commands and skills —
configure the local MCP server directly instead, which pulls the
`memtomem[all]==0.7.17` runtime from PyPI:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "memtomem": {
      "type": "local",
      "command": ["uvx", "--python", "3.12", "--isolated", "--from", "memtomem[all]==0.7.17", "memtomem-server"],
      "enabled": true,
      "timeout": 60000,
      "environment": {"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

The plugin supports macOS, Linux, and Windows through WSL. Native Windows has
not been verified.

## Korean keyword search

This plugin starts memtomem without the `korean` extra. If your store uses the
Korean-optimized preset (`search.tokenizer: kiwipiepy`), the server it starts falls
back to another tokenizer and Korean keyword search can miss notes. Running your own
Korean-capable server next to it does not fix that. See
[Korean keyword search with agent plugins](https://github.com/memtomem/memtomem/blob/main/docs/guides/korean-keyword-search.md) for the repair.

## Safety and precedence

- Search, recall, status, stats, list, and read tools are allowed.
- Add and index require confirmation.
- The broad `mem_do` dispatcher is denied.
- An existing `mcp.memtomem`, command of the same name, same-named user skill,
  or memtomem-specific permission rule wins over the plugin default. The
  dedup is keyed on the exact `memtomem` name — a manual server under any
  other key is not deduplicated and both servers would run, so keep manual
  entries named `memtomem`.

OpenCode's `--auto` mode approves `ask` decisions, and agent-level permissions
can override global settings. Review those settings before using write commands.
