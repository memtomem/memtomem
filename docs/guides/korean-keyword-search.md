# Korean keyword search with agent plugins

The memtomem plugins for Claude Code, Codex CLI, OpenCode, Antigravity CLI, Cursor,
OpenClaw and Hermes start the server with the `onnx` extra only, not the `korean` one,
so the server they start has no Kiwi morphological tokenizer. Adding `korean` to every
plugin launch was rejected for its download size (#2647).

This matters only for a store whose `search.tokenizer` is `kiwipiepy`, which the
`mm init` **Korean-optimized** preset sets. A server without Kiwi falls back to
`unicode61` and keeps indexing, so one keyword index ends up holding two token forms. A
Korean query with a particle or an ending, such as `예산을` or `결정했다`, can then miss
the notes that were indexed the other way. On the server that fell back, a bare stem
such as `예산` can still find both, and dense (semantic) search can return the missed
notes anyway, so a quick test can look fine.

The steps below do not switch a `unicode61` store to Kiwi. They repair a store that is
already on `kiwipiepy`.

## Check whether a server is affected

Ask the agent for memtomem status (`mem_status`). The server is affected when status
shows `search.tokenizer` as `kiwipiepy` and either of these warnings:

- `tokenizer_fallback`: this process tokenizes with `unicode61`, or has no Kiwi installed.
- `tokenizer_switch_pending`: this server's backend is still set to another tokenizer,
  because the switch to `kiwipiepy` has not taken effect in this process.

Either way, the rows this server indexes are tokenized differently from Kiwi's.

Note the reported `DB path` as well. A relative store path resolves against the
server's working directory, which differs by host, so make sure every server you repair
opens the same store.

## One server per host

Running a Korean-capable server next to the plugin's bundled one does not help: the
bundled server keeps writing `unicode61` rows into the same index. Each host must end up
with exactly one memtomem server, and that server must have the `korean` extra.

To keep the plugin's skills and commands, register the server yourself with `korean`
added to the plugin's extras: `memtomem[onnx]==<version>` becomes
`memtomem[onnx,korean]==<version>`, everything else in the launch unchanged. An
installation that already has the extra works as well: `memtomem[all]` includes
`korean`. Then make sure the host runs only your entry.

| Host | Keeping one server, the Korean one |
|---|---|
| Claude Code | Register at user scope: `claude mcp add -s user memtomem -e MEMTOMEM_TOOL_MODE=core -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -e ORT_DISABLE_TELEMETRY=1 -- uvx --python 3.12 --from 'memtomem[onnx,korean]==<version>' memtomem-server`. A manual entry with a different launch does **not** replace the plugin's server: both connect. Run `mm doctor --mcp-client claude --reconcile keep-manual`, then repeat with `--apply` ([Keep manual MCP and plugin skills](mcp-clients.md#keep-manual-mcp-and-plugin-skills)). This removes the plugin’s bundled server for every project, so register the manual entry at user scope. Removing the manual entry or matching the plugin’s exact launch command drops the `korean` extra. Uninstalling the plugin keeps the extra but removes the plugin’s skills. |
| Codex CLI | A manual `[mcp_servers.memtomem]` entry named exactly `memtomem` takes precedence over the plugin's server (measured on codex-cli 0.145.0); under any other name both can start. Check with `mm doctor --mcp-client codex` ([Keep manual MCP and plugin skills](mcp-clients.md#keep-manual-mcp-and-plugin-skills)). |
| Antigravity CLI | The plugin's server (`memtomem_memtomem`) runs next to a manual one. Run `mm doctor --mcp-client agy --reconcile keep-manual`, then repeat with `--apply`. The manual server keeps its own working directory, the workspace, where the bundled one starts in the plugin directory, so check the DB path and project scope again afterwards ([plugin README](../../packages/memtomem-antigravity-plugin/README.md#scope)). |
| OpenCode | An existing `mcp.memtomem` entry wins over the plugin's ([plugin README](../../packages/opencode-memtomem/README.md#safety-and-precedence)). The plugin denies `mem_do` by default, so run the rebuild below from another server that opens the same store, or with `mm config set`. |
| Cursor | The plugin adds a second server next to a manual one, and there is no supported way yet to keep its skills with your own server. Remove the plugin and keep a manual entry ([Cursor guide](integrations/cursor.md)). Keeping the plugin's skills is tracked in #4084. |
| Kimi Code | No bundled server: the only one is your own entry in `mcp.json` ([Kimi Code guide](integrations/kimi-code.md#register-the-mcp-server)). An entry that launches `memtomem[all]` already has the extra; one that launches other extras needs `korean` added. |
| OpenClaw | Add an entry named exactly `memtomem` to OpenClaw's own MCP servers, then restart the Gateway: `openclaw mcp set memtomem '{"command":"uvx","args":["--python","3.12","--from","memtomem[onnx,korean]==<version>","memtomem-server"],"env":{"MEMTOMEM_TOOL_MODE":"core","MEMTOMEM_EXTRA_TOOLS":"mem_update_coverage","ORT_DISABLE_TELEMETRY":"1","PYTHON_DOTENV_DISABLED":"1"}}'`. The Gateway then started this entry in place of the bundle's server, and the bundle's skills stayed enabled. The same entry under another name (`memtomem-ko`) started both servers under the default tool policy. Your entry's server started in the Gateway's working directory, where the bundle's started in the plugin's directory, so check the DB path again. Measured on macOS with OpenClaw 2026.12.14 and a Gateway run in the foreground and restarted after each change; a Gateway run as a service was not tested. Another way to keep the bundle's server from starting, and why it is not recommended, is in the [bundle README](../../packages/memtomem-openclaw-bundle/README.md#korean-keyword-search). |
| Hermes Agent | A `config.yaml` server entry with the same name replaces the plugin's. Follow the [Hermes plugin README](../../packages/memtomem-hermes-plugin/README.md#korean-keyword-search), which also covers its working directory and environment rules. |

For Claude Code, close every Claude session before `--apply`. Afterwards, `claude mcp list`
must show only your entry. If the plugin's server (`plugin:memtomem:memtomem`) still
connects, stop before the repair below. When the plugin is installed from a local
directory marketplace (`claude plugin list` shows `Read from:` that directory),
`mm doctor` reports an incomplete inspection (exit `2`) and refuses `--reconcile`,
because Claude reads the plugin from that source directory rather than the cache;
manage the duplicate manually and confirm with `claude mcp list`.

A plugin update or reinstall can restore the bundled server entry. Afterwards, run the
`mm doctor --mcp-client` check again on Claude Code, Antigravity and Codex, and check the
host's list of MCP servers on the others. On Claude Code, check `claude mcp list` as well,
for the reason above. On OpenClaw, whether an update or reinstall of the bundle changes your
`mcp.servers` entry was not tested. Check that `openclaw mcp list` still lists `memtomem`,
restart the Gateway, and ask for `mem_status` again: it must show the same DB path,
`search.tokenizer` as `kiwipiepy`, and neither `tokenizer_fallback` nor
`tokenizer_switch_pending`. A `CWD` in the plugin's directory
(`~/.openclaw/extensions/memtomem` on a default install) is a sign that the bundle's server
answered, unless the Gateway itself runs there.

The `--mcp-client` and `--reconcile` options need memtomem 0.7.1 or later. Without `mm`
on your `PATH`, run them as `uvx --from 'memtomem==<version>' mm doctor …`.

## Repair the index

1. Give the `korean` extra to every process that opens this store, including the ones
   you only search from: a search tokenizes the query the same way, and every server and
   `mm web` re-indexes the files it sees change. That means the MCP servers of all your
   agents, `mm web`, `mm shell`, and applications embedding memtomem.
2. Let running indexing commands finish, then restart those processes, each with
   `search.tokenizer` set to `kiwipiepy`.
3. On each MCP server, check status: it must show `search.tokenizer` as `kiwipiepy`, with
   neither `tokenizer_fallback` nor `tokenizer_switch_pending`. After memtomem 0.8.0 it also
   shows the version after `Keyword search:`, such as `kiwipiepy 0.26`. That must be the same
   on every server, and `mm web`, `mm shell` and applications need that version too, because
   another minor version splits some words differently
   ([how to align them](configuration.md#rebuild-the-keyword-index)). A `kiwipiepy` setting that
   was never saved is lost on restart, and the warning with it, so check the tokenizer as
   well as the warnings.
4. Rebuild the keyword index once, from one of those servers, through an MCP client
   connected to it:
   `mem_do(action="config", params={"key": "search.tokenizer", "value": "kiwipiepy"})`.
   Its reply should say `FTS index rebuilt with kiwipiepy`.
   `mm config set search.tokenizer kiwipiepy` does the same only where that `mm` has the
   `korean` extra, shows the same version in `mm status` and opens the same store (same
   config, environment and working directory), and where no environment variable sets the
   tokenizer: with one, the command can remove the saved setting.

Steps 1–3 alone are not enough. A repaired server tokenizes the query with Kiwi, so it
can now miss the notes the fallback indexed, the other way round from before. Only the
rebuild in step 4 rewrites those rows.

The warnings and replies above are memtomem 0.7.17's. `tokenizer_switch_pending` exists
from 0.7.17, and the rebuild reply names its tokenizer from 0.7.11; a server older than
that does not show them.

Measured on macOS with Claude Code 2.1.331, memtomem 0.7.17 and BM25 search only: two
notes containing `예산을`, one indexed through the plugin's server and one through a
Korean-capable server. Searching for `예산을`, the plugin's server found only its own note.
After the `keep-manual` repair and before the rebuild, the Korean server found only the
other one. After the rebuild it found both. Searching for the bare stem `예산` found both
notes on the plugin's server too.
