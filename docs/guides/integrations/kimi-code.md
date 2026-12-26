# Kimi Code x memtomem Integration Guide

Kimi Code can use the same local memtomem store as Claude Code and Codex CLI.
The integration has two independent parts: one stdio MCP registration for the
memory tools, and a portable Agent Skills bundle for guided workflows. The
bundle is not a Kimi plugin and does not install hooks or slash commands.

## Register the MCP server

Kimi reads `~/.kimi-code/mcp.json`, or `$KIMI_CODE_HOME/mcp.json` when that
environment variable is set. memtomem `0.4.0` and later write that path, so
`uvx --from 'memtomem==0.8.0' mm init --mcp kimi` is the shortest route.
Releases up to and including `0.3.14` wrote the legacy `~/.kimi/mcp.json`
layout, which current Kimi Code does not read — move the entry if you
registered with one of those. To write the file by hand instead, it needs
exactly one `memtomem` entry. Its launch is the no-install one: the `[all]`
extras let the server open a store configured for a local ONNX model, and
`--python 3.12` is there because without it the launch can stop before the
server starts when uv picks a Python older than 3.12. An existing entry whose
`command` is `uvx`, whose `args` name `memtomem[<extra>]` and ask for no
Python, hand-written or written by `mm init`, can stop that way: add
`"--python", "3.12"` at the front of its `args`. The flag in turn needs a copy of
Python 3.12 that uv can find or download, for this entry and for the one
`mm init --mcp kimi` writes when run from `uvx`. If automatic downloads are disabled (`python-downloads = "never"` or `"manual"` in its
configuration) and you have only a newer version, uv reports `No interpreter found for
Python 3.12`. Then install Python 3.12 first, or install memtomem with the
Python you have (`uv tool install --python 3.13 'memtomem[all]'`, with your
version in place of `3.13`) and set
`"command": "memtomem-server"` with no `args`. The `env` block exposes
`mem_update_coverage`, which the `memtomem-harvest` skill needs for its
default incremental mode and for `full` and `backfill`; without that setting the skill
stops before writing whenever a coverage call is due, while `topic` still
works. `mm init` writes the same `MEMTOMEM_EXTRA_TOOLS` line in memtomem
`0.7.3` and later (the entry below also states the default `core` tool mode, which
`mm init` leaves out). `mm init` from 0.7.2 and earlier writes no `env`
block, so add the `MEMTOMEM_EXTRA_TOOLS` line by hand to an entry it wrote:

```json
{
  "mcpServers": {
    "memtomem": {
      "command": "uvx",
      "args": ["--python", "3.12", "--isolated", "--from", "memtomem[all]==0.8.0", "memtomem-server"],
      "env": {"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}
    }
  }
}
```

From a source checkout of this repository, `uv run mm init --mcp kimi`
already writes the current path and can replace the manual file.

If Claude Code and Codex CLI are already configured, do not create a second
Kimi entry under another name. Each client may run its own stdio server
process, but all three entries must point to the same memtomem configuration
and store.

## Load the skills

During development, point Kimi at the generated bundle:

```bash
kimi --skills-dir /path/to/memtomem/packages/memtomem-kimi-skills/skills
```

For regular use, copy the individual children of `skills/` into
`~/.kimi-code/skills/`. Start a new Kimi session after changing MCP or skill
configuration.

The `memtomem-update` skill was renamed `memtomem-harvest` (Kimi skills `0.2.33`).
A copy installed before that stays in place and keeps answering to the old name, so
delete `~/.kimi-code/skills/memtomem-update/` when you copy the new skills in.

The bundle contains nine workflows. Search, recall, and status are read-only
and may be selected implicitly; remember, index, setup, handoff, brief, and
harvest require an explicit request. To verify the connection, ask Kimi:

```text
Use the memtomem-status skill to inspect the current memory index.
```

## Project handoff

From the repository's main checkout, not a linked worktree, initialize the private
project tier once:

```bash
cd /path/to/project
uvx --from 'memtomem==0.8.0' mm mem init --scope project_local
```

Then use the handoff skill explicitly:

```text
Use the memtomem-handoff skill to resume the newest handoff for kimi-code.
```

The skill reads only `scope=project_local` from `shared:<project-slug>` and
compares the stored root, commit, and worktree summary with live Git. It never
falls back to personal memory or treats the record as authoritative.

See [Cross-runtime sequential handoff](cross-runtime-handoff.md) for the full
Claude Code → Codex CLI → Kimi Code round trip.
