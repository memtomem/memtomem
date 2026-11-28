# OpenCode x memtomem Integration Guide

`opencode-memtomem` is a configuration-only OpenCode plugin. It installs the
exact-pinned memtomem MCP server, nine slash commands, and three read-only
skills without adding event hooks or automatic indexing.

## Compatibility

- OpenCode `>=1.17.18 <2`
- macOS, Linux, or Windows through WSL
- `uvx` available on `PATH`, and a Python 3.12 it can find or download (the
  plugin's server launch asks for 3.12)

Native Windows has not yet been verified.

## Install

This page pins `opencode-memtomem@0.3.42`, the npm release built for this
core version (bundling core `0.7.14`). It becomes installable only after the
release workflow that its versioned `opencode-v*` tag starts has published it, and that
happens after the version bump merges, so a page read from `main` in between
can name a version npm does not serve yet. Before copying the configuration
below, run `npm view opencode-memtomem@0.3.42 version`: it prints the requested
version once npm serves it and fails while it does not; add the pin only once
it prints. An earlier published release follows its own release's docs, not
this page.

Add the pinned plugin through OpenCode's singular `plugin` configuration key
(there is no `opencode plugin add` command):

```json
{"plugin": ["opencode-memtomem@0.3.42"]}
```

Upgrade if your `plugin` array still pins `0.1.3` or older: those releases
bundle pre-`0.3.14` cores, whose `mcp` dependency has no `<2` upper bound,
so a fresh resolve picks up `mcp` 2.x and fails at import (#1978).

Upgrade if your pin is `0.3.3` or older and your memtomem configuration selects
an ONNX embedding provider, such as the E5 CPU profile: those releases start the
server without the ONNX dependencies (#2453). The plugin never replaces an
`mcp.memtomem` entry you already define, so a hand-written entry keeps its own
launch command — update or remove it to use the plugin's.

For development from this repository, build the package and point the same
`plugin` array at `packages/opencode-memtomem/dist/server.js`.

Restart OpenCode, then verify:

```text
/memtomem-status
/memtomem-search deployment decisions
```

### Manual MCP alternative

If you only need the MCP tools — without the plugin's bundled slash commands
and skills — configure memtomem as a local MCP server in `opencode.json`
instead:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "memtomem": {
      "type": "local",
      "command": ["uvx", "--python", "3.12", "--isolated", "--from", "memtomem[all]==0.7.14", "memtomem-server"],
      "enabled": true,
      "timeout": 60000,
      "environment": {"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

That launch needs a Python 3.12 that uv can find or download. Where uv may not
download Python on its own (`python-downloads = "never"` or `"manual"` in its
configuration) and only a newer Python is installed, it stops with `No interpreter found for
Python 3.12`: install a Python 3.12 first, or install memtomem with the Python
you have (`uv tool install --python 3.13 'memtomem[all]'`, with your version in
place of `3.13`) and use `"command": ["memtomem-server"]`.

`MEMTOMEM_EXTRA_TOOLS` matters once you add the plugin too: an existing
`mcp.memtomem` keeps serving (see the permission policy below), and the
plugin's `/memtomem-harvest` needs `mem_update_coverage` outside `topic` mode.

Restart OpenCode and call `memtomem_mem_status` to verify this path.

## Included surfaces

| Surface | Included behavior |
|---|---|
| MCP | Exact-pinned `memtomem[onnx]==0.7.14`, core tool mode (plugin); `[all]` no-install runtime (manual MCP) |
| Commands | `memtomem-search`, `recall`, `status`, `remember`, `index`, `setup`, `handoff`, `brief`, `harvest` |
| Skills | Read-only `search`, `recall`, and `status` |

OpenCode prefixes MCP tools with the server name, so prompts use names such as
`memtomem_mem_search`.

## Permission policy

The plugin allows the dedicated read tools, asks before add/index, and denies
the broad `memtomem_mem_do` dispatcher. Existing memtomem-specific permission
rules, an existing `mcp.memtomem`, same-name commands, and same-name user
skills take precedence. That precedence is keyed on the exact `memtomem`
name: a manual server registered under any other key (say
`mcp."memtomem-local"`) is not deduplicated — both servers would run against
the same store, with tools under both prefixes — so keep manual entries named
`memtomem`.

OpenCode's `--auto` option approves `ask` decisions. Agent-level permissions
can also override global permissions, so review both before using write
commands. The plugin deliberately does not install automation hooks; indexing
occurs only through an explicit command or tool call.
