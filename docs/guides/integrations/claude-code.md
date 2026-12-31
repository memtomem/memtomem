# Claude Code x memtomem Integration Guide

**Audience**: Claude Code users who need to automate memory tasks
**Prerequisites**: memtomem installation complete ([Quick Start](../getting-started.md)), Claude Code installed
**Estimated Time**: About 15 minutes

Prefer a short first-success path? Follow the [Claude Code & Codex CLI plugin
quickstart](../plugin-quickstart.md) ([한국어](../vibe-coding-getting-started-ko.md)),
then return here for automation and advanced setup.

**On this page**

- [Overview](#overview)
- [MCP Server Setup](#mcp-server-setup)
- [Verify Connection](#verify-connection)
- [First Indexing](#first-indexing)
- [Hooks Automation Setup](#hooks-automation-setup)
- [Tool Usage Guidelines (Add to CLAUDE.md)](#tool-usage-guidelines-add-to-claudemd)
- [Usage Scenarios](#usage-scenarios)
- [Built-in Memory vs memtomem Comparison](#built-in-memory-vs-memtomem-comparison)
- [Cross-runtime handoff](#cross-runtime-handoff)
- [Frequently Asked Questions](#frequently-asked-questions)
- [Cross-runtime agent context with mm context](#cross-runtime-agent-context-with-mm-context)
- [Next Steps](#next-steps)

---

## Overview

Claude Code has its own memory system including CLAUDE.md, MEMORY.md, topic files, and hooks.
memtomem **does not replace** these, but complements Claude Code with **semantic search** it lacks.
Use Claude Code hooks to automate memory tasks.

### Role Separation Between the Two Systems

| Purpose | Responsible System |
|---------|--------------------|
| Project instructions (full loading) | CLAUDE.md |
| Auto-memory index (200-line limit) | MEMORY.md + auto-memory |
| Per-topic file on-demand reading | Claude Code built-in |
| Project document **semantic search** | memtomem (`mem_search`) |
| Hooks-based automation pipeline | memtomem CLI + hooks |

---

## MCP Server Setup

### Option A: Install the safe base plugin

The memtomem plugin bundles the exact-pinned MCP server and nine focused slash
commands. Read workflows can be selected automatically; write and setup
workflows require direct invocation.

Before `/plugin install`, review existing registrations in `/mcp`, then run
the diagnostic from the project you want to inspect:

```bash
uvx --python 3.12 --from "memtomem[all]==0.8.0" mm doctor --claude-mcp
```

This command and the plugin server require a copy of Python 3.12 that uv can
find or download. If downloads are disabled, follow the instructions after
the installation commands.

The pin is there because installing the plugin registers an MCP server; it does
not put `mm` on your PATH. If you already have the CLI installed,
`mm doctor --claude-mcp` is the same check. Neither is required — `/mcp` and the
remediation guidance below cover the same ground. The diagnostic reads registrations without
connecting to MCP servers. `--json` emits `status`, `complete`, and `findings`,
plus current/prospective risk and whether an existing registration can be reused.
Exit codes are `0` (no detected conflict), `1` (duplicate risk), and `2`
(incomplete inspection). The prospective check uses this CLI release's generated
plugin contract; an installed plugin is checked against its actual manifest.
The marketplace can serve a plugin newer than that release, with a different
launch command, so repeat the diagnostic after installing.
It does not intercept Claude's installation command.

```
/plugin marketplace add memtomem/memtomem
/plugin install memtomem@memtomem
```

For project-scoped onboarding, run `claude plugin install memtomem@memtomem --scope project`
from that project directory instead. The [plugin quickstart](../plugin-quickstart.md#3-path-a-install-the-claude-code-plugin)
explains effective enablement and disabling a manual server only in that project.

The plugin launches the server via an exact reviewed
`uvx --python 3.12 --from memtomem[onnx]==<version>` pin, so
[uv](https://docs.astral.sh/uv/) must be on your PATH, and the server needs a copy of
Python 3.12 that uv can find or download. If you disable automatic downloads (`python-downloads =
"never"` or `"manual"` in its configuration), the server does not start on a
machine with only a newer Python until you install Python 3.12
(`uv python install 3.12` downloads one under `"manual"`, not under `"never"`);
[Option B](#option-b-register-the-mcp-server-manually) can use the Python you
have. BM25 works with the default `embedding.provider=none`; embeddings are
optional.

> **Already registered via `claude mcp add`?** What happens depends on
> whether your manual entry launches the server with the **same command and
> arguments** as the plugin — `uvx --python 3.12 --from 'memtomem[onnx]==0.8.0' memtomem-server`
> (environment variables are not compared; measured on Claude Code 2.1.218):
>
> - **Same command** — Claude Code suppresses the plugin-managed copy, your
>   manual registration keeps winning, and tools keep their
>   `mcp__memtomem__mem_*` names. Environment differences are reported separately;
>   the manual entry wins, including its environment.
> - **Different command** — and the manual registrations this guide and
>   [mcp-clients.md](../mcp-clients.md) teach (`memtomem-server` from your
>   environment, or `uvx --python 3.12 --isolated --from
>   "memtomem[all]==0.8.0" memtomem-server`) *are* different — **duplicate registrations are possible**,
>   exposing tools under
>   `mcp__memtomem__mem_*` plus `mcp__plugin_memtomem_memtomem__mem_*`.
>
> To check the actual session, run `/mcp`. Two tool namespaces suggest
> duplicate registrations; they do not prove two live processes or shared
> storage. Then pick one:
>
> - **Keep the plugin** (recommended) — remove the manual entry; tools become
>   `mcp__plugin_memtomem_memtomem__mem_*`:
>
>   ```bash
>   claude mcp remove memtomem -s user   # use the diagnosed name and scope
>   ```
>
> - **Keep the manual entry** (you need the `[all]` extras or a source
>   checkout) — run `/plugin uninstall memtomem@memtomem`, or re-add the
>   manual entry with the plugin's exact command above so the plugin copy is
>   suppressed and the bundled slash commands stay.
>
> Either way the bundled slash commands work — their allowlists cover both
> tool namespaces. If your own settings
> allowlist `mcp__memtomem__mem_*`, update it when you remove the
> manual entry.

Prefer manual registration without shipped skills? Use
Option B below.

### Option B: Register the MCP server manually

`mm init --mcp claude` and `mm init --mcp json` now perform the same preflight.
They preserve and reuse an existing usable manual or plugin connection rather
than adding another registration. Conflicts or incomplete inspection defer the
MCP step; `--mcp skip` lets you initialize the store independently. A Claude
registration failure or timeout never writes a fallback `.mcp.json`.

This includes explicit JSON generation because a project-root `.mcp.json` is
also loaded by Claude. If Claude is unavailable, the preflight is incomplete
and that generation is deferred. Existing hand-written configuration examples
below remain available for intentional manual setup.

The diagnostic applies local > project > user name precedence and separates
disabled or pending-approval entries from usable ones. It respects
`CLAUDE_CONFIG_DIR`; it reports unsupported wrappers, malformed configuration,
managed policy, or unresolved parent project configuration as incomplete.
Run from the actual project root. CLI-only flags such as `--mcp-config`,
`--strict-mcp-config`, `--settings`, and `--plugin-dir` are outside this on-disk
inventory: `/mcp` remains the authority for that session.

#### Pick an installation scope

Choose one of three Claude Code MCP scopes based on who needs access
to the server.

| Scope | Storage | Shared with | When to use |
|-------|---------|-------------|-------------|
| `local` (default) | `~/.claude.json` → `projects."<cwd>".mcpServers` | Only this project × this user | Personal setup — private paths/tokens, or testing before committing |
| `project` | `<project-root>/.mcp.json` (committed to git) | Everyone who clones the repo | Team-wide shared server |
| `user` | `~/.claude.json` → top-level `mcpServers` | This user across every project | General-purpose server not tied to one project |

**Precedence** when the same server name exists in multiple scopes:
`local` > `project` > `user` > plugins > Claude.ai connectors. Adding a
`local` entry lets you override a shared `project` server with personal
credentials without editing the committed file.

**Trust prompt**: `project` servers from `.mcp.json` require
workspace-trust approval on first use — cloning an unknown repo never
silently spawns an MCP server.

#### Add via command (`local` / `user`)

```bash
# User scope — install once, available in every project
claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- memtomem-server

# Local scope — this project only, not committed (omitting -s is the same)
claude mcp add memtomem -s local -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- memtomem-server

# Source install (running from a git clone)
# claude mcp add memtomem -s user -e MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- uv run --directory /path/to/memtomem memtomem-server
```

`-e` must come before the `--`: everything after it is the server's command.
The variable exposes `mem_update_coverage`, which the plugin's `harvest`
workflow needs outside `topic` mode when it talks to this server (see
[Project workflows](../project-workflows.md)).

Both `-s local` and `-s user` write to `~/.claude.json` — no need to edit
that file by hand.

The direct command preserves the extras in the persistent environment used by
`mm`. For a no-install setup, use `uvx --python 3.12 --isolated --from
"memtomem[all]==0.8.0" memtomem-server`, which needs a copy of Python 3.12 that uv can
find or download. If automatic downloads are disabled and you have only a newer
version, uv reports `No interpreter found for Python 3.12`. Install
Python 3.12 first, or install memtomem with the Python you have
(`uv tool install --python 3.13 'memtomem[all]'`, with your version in place of
`3.13`) and use the direct command above. If an older user-scope registration
already exists, replace it explicitly:

```bash
claude mcp remove memtomem -s user
mm init
```

#### Project scope via `.mcp.json`

For a team-shared setup, commit a `.mcp.json` at the project root:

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

Teammates see this server after approving the workspace-trust prompt on
first use. To run against personal credentials without touching the
shared file, add a `-s local` entry with the same name — local wins.

The server reads its settings from `~/.memtomem/config.json`. Put a setting in
the `env` block only for an intentional highest-precedence override; see the
[MCP client configuration guide](../mcp-clients.md#11-environment-variable-overrides).
`MEMTOMEM_EXTRA_TOOLS` is not a setting: the server reads it at launch, before
any configuration, so it belongs in the entry.

---

## Verify Connection

In Claude Code (or run `/memtomem:status` if using the plugin):

```
Call the mem_status tool
```

Example of a successful response (abridged; the embedding, watcher, paths,
and counts vary by install):

```
memtomem Status
==============
Storage:   sqlite
DB path:   ~/.memtomem/memtomem.db
Embedding: ollama / nomic-embed-text
Dimension: 768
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
Keyword search:  unicode61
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
lists are capped. Use `mm status --json` to inspect every absolute source
path.

Or skip the editor and run the same check directly:

```bash
mm status
```

`mm status` prints the same output as `mem_status`. Use it when
the editor hasn't reconnected yet, or for scripted health checks.

> **MCP Reconnection**: After changing `.mcp.json`, restart Claude Code or use the `/mcp` command to reconnect.

---

## First Indexing

```
Index my ~/notes directory
```

Agent:
```
mem_index(path="~/notes", recursive=True)
→ Indexing complete:
  - Files scanned: 47
  - Total chunks: 1284
  - Indexed: 1284
  - Skipped (unchanged): 0
  - Deleted (stale): 0
  - Duration: 3200ms
```

---

## Hooks Automation Setup

Automation is intentionally a second plugin because it reads every submitted
prompt and indexes files after successful Write/Edit tool calls. Install it
only when those side effects are wanted:

```text
/plugin install memtomem-automation@memtomem
```

Install the exact CLI version expected by the automation bundle:

```bash
uv tool install --python 3.12 memtomem==0.8.0
```

That command installs no extras. If your store uses a local ONNX model (the
`mm init` English and Korean presets do), install `'memtomem[onnx]==0.8.0'`
or `'memtomem[all]==0.8.0'` instead; a base-only `mm` reports the missing
ONNX dependencies rather than indexing.

The command requires a copy of Python 3.12 that uv can find or download.
If Python 3.12 is missing and you are offline or have set
`python-downloads = "never"` or `"manual"`, uv reports
`No interpreter found for Python 3.12`.

Install Python 3.12 first. The command `uv python install 3.12` can download
it with `"manual"` but not with `"never"`. You can also use your installed
Python version. Run `uv tool install --python 3.13 memtomem==0.8.0`
with your version in place of `3.13`. Keep the exact memtomem version in
either case. The dispatcher checks the `mm` version at session start.

Already have memtomem installed as a uv tool? Run `mm upgrade --version 0.8.0`
instead of reinstalling; the
[CLI reference](../reference/data-config-cli.md#cli-reference) covers what it
preserves and stops.

The bundled dispatcher reads Claude's hook JSON from stdin; it never expands
prompt or tool fields as shell variables. It validates the `mm` version at
session start and fails open when input or dependencies are invalid. Logs live
under `${CLAUDE_PLUGIN_DATA}/hook.log` and contain command status, not prompt
content. The dispatcher runs through `uv`, including on Windows where a
`python3` alias may not exist. It runs on the interpreter uv finds first, which
may be an older system Python: it needs Python 3.8 or newer, while `mm` itself
needs Python 3.12 or newer, which its install command asks uv for.

The plugin also has an option called **Quiet memory**, off by default. It saves
decisions and fixes from the messages of commits, and what you settle in the
conversation, as Markdown files, and replaces the prompt search with one that stays silent unless a note matches the
current work. The
[plugin README](../../../packages/memtomem-claude-automation-plugin/README.md#quiet-memory-off-by-default)
says how to turn it on, what it saves, and how to undo it.

<details>
<summary>Which settings file gets written? (hook tiers)</summary>

> **Tier** (ADR-0010 §3; ADR-0016 §2 settings special-case): for
> settings, the `hooks.target_scope` tier selects the **runtime fan-out
> target** under `~/.claude/` or `<project>/.claude/`, not a canonical
> residency — settings have one canonical file at
> `<project>/.memtomem/settings.json` regardless of tier. The three
> values: `user` (default) → `~/.claude/settings.json`; `project_shared`
> → `<project>/.claude/settings.json` (committed); `project_local` →
> `<project>/.claude/settings.local.json` (gitignored). CLI
> per-invocation override: `mm context sync --include=settings
> --scope=project_local`. In the Web Context Gateway, the Hooks panel
> uses the selected tier (`target_scope`), as do Skills and Subagents.

</details>

### Hook Event Summary

| Hook Event | Trigger Timing | memtomem Action |
|------------|---------------|----------------|
| `SessionStart` | When a Claude Code session starts | Validate the exact `mm` dependency; do not create an episodic session |
| `UserPromptSubmit` | Before a prompt is processed | Search prompts longer than 20 characters and return up to three results as `additionalContext` |
| `PostToolUse` (`Write|Edit`) | After a Write/Edit tool call | Validate the path and queue supported source files with a 5-second debounce window |
| `PostToolUse` (`Bash` or `PowerShell`, `git` commands only) | After Claude runs git | Nothing unless quiet memory is on |
| `Stop` | After each completed response | Flush the index queue; never close the memtomem session |

The table describes the default. With quiet memory on, `UserPromptSubmit` and
`Write|Edit` show matching notes instead of search results, a diff that
Claude reads with git can show a note about it, commits can be saved as notes, and
indexing runs without making Claude wait.

### Important Caveats

- **Short prompt guard**: Prompts of 20 characters or fewer are skipped to avoid noise from "yes", "ok", etc.
- **Input safety**: JSON is parsed without invoking a shell and queries are capped at 500 characters.
- **Error logging**: diagnostics are isolated in `${CLAUDE_PLUGIN_DATA}/hook.log`.
- **No session lifecycle automation**: `Stop` fires after every response, not when the Claude session exits. Session start/end tracking remains manual.
- **Allowlist + blocklist**: Write and Edit hooks accept supported source extensions case-insensitively and skip build, cache, virtualenv, dependency, and VCS directories.
- **Debounce mechanics**: changed paths enter the memtomem queue and `Stop` performs the final synchronous flush.
- **STM proxy overlap**: If using [memtomem-stm](https://github.com/memtomem/memtomem-stm) (separate package), hooks are redundant — the proxy already handles surfacing and indexing.

### Detecting duplicate hooks across tiers

Claude Code 2.x merges hook entries from all three settings tiers
(`~/.claude/settings.json`, `<project>/.claude/settings.json`,
`<project>/.claude/settings.local.json`) additively, so a memtomem-managed
hook duplicated across tiers fires once per tier — silent double-execution.

`mm context sync --include=settings` and the Web UI hooks panel scan the
non-active tiers before write and surface a non-blocking warning when
duplicates exist. For CI / scripting use, run the on-demand check:

```bash
mm context settings-doctor               # exits 0 if clean (or warnings only), 1 if duplicates/malformed
mm context settings-doctor --json        # structured output for scripting
mm context settings-doctor --scope=project_local   # one-shot scope override
```

The doctor checks three axes:
1. **Cross-tier duplicates** (exits 1 if found)
2. **Malformed matchers** (non-string matchers, exits 1 if found)
3. **Unportable hook commands** (advisory warning, exits 0 on standalone run)

The unportable-command check is a literal text scan, not a shell parser. It
reports each home root written in a hook command in canonical settings or a
runtime tier: `/home/<user>`, `/Users/<user>`, `C:\Users\<user>`, or the
current `$HOME` when it lives elsewhere. A root counts wherever it appears —
inside quotes, heredocs, `${VAR:-default}` fallbacks, and comments too — unless
it is part of a longer path such as `/opt/home/x`, `./home/x`, or
`$HOME/home/x`. Rewrite such commands with `$HOME`, `~`, or a repo-relative
path. JSON output includes an `unportable_commands` array with the source,
tier, path, event, rule/hook index, command, and the root as
`unportable_literal`, and reports `"status": "advisory"` when nothing else was
found; the exit code stays 0.

A clean result does not mean the hooks are portable: paths assembled at run
time, other absolute paths (`/opt/homebrew` vs `/usr/local`), and scripts that
themselves reference a home directory all pass. Expect occasional false
positives, such as `"$HOME"/home/...` or a root in a comment.

A settings file that exists but cannot be read (invalid JSON, not a JSON
object, unreadable, not a file, or a broken symlink) is not silently treated as clean: the doctor
lists it under `unscanned_settings` with a reason, `--json` reports
`"status": "incomplete"` when no duplicates or malformed matchers were found,
and the exit code stays 0.
`--json` `status` names the first axis with findings, in the order
`duplicates`, `malformed`, `incomplete`, `advisory`; it is `clean` only when
every axis is empty.
The same warning rides the sync and MCP warning surfaces.

> [!NOTE]
> **Settings vs Artifact Scope Asymmetry**
> Canonical hook settings are always rooted in the project (`.memtomem/settings.json`) and shared across the workspace, whereas context artifacts are tier-based. This makes absolute home directory literals in canonical settings particularly hazardous when sharing settings across different machines and team members.

The doctor also reports any hook rule whose present `matcher` is not a string.
JSON output includes a `malformed_matchers` array with the source, tier, path,
event, rule index, and matcher type. A matcher may be omitted for match-all;
`null`, numbers, arrays, and objects are malformed.

Malformed rules ride the same non-blocking warning surface as duplicates:
`mm context sync|diff --include=settings`, the `mem_context_diff` MCP tool, and
the Web UI hooks panel all report them. In the panel's payload,
malformed rules in the **target tier** appear under `target_hooks.malformed`
(with an `owned` flag), while malformed rules in the **canonical** file are
dropped before indexing and reported as `matcher_warnings`.

Claude Code ignores such a rule for hook matching, so it is invisible to
duplicate detection and would otherwise go unnoticed until a copy or migrate
that touches that file refused to run.

Unportable hook commands and unscanned settings files ride the same
non-blocking warning surface on CLI (`mm context sync|diff --include=settings`)
and MCP (`mem_context_diff`).

<details>
<summary>Fixing duplicates — migrate and copy hooks across tiers and projects</summary>

The match is by canonical signature (event + matcher + command shape, with
whitespace normalized) so a hand-edited variant of a memtomem-managed entry
still classifies. Detection is non-mutating; the action surface is the
companion `mm context settings-migrate` subcommand:

```bash
mm context settings-migrate --from=user --to=project_local           # dry-run
mm context settings-migrate --from=user --to=project_local --apply   # mutate
mm context settings-migrate --from=user --to=project_local --json    # CI / scripting
mm context settings-migrate --from=project_local --to=project_shared \
    --apply --confirm-project-shared                                 # tracked tier
```

Default is a dry-run preview; pass `--apply` to mutate disk. The migrator
takes the canonical rule from `.memtomem/settings.json` (so the target
ends up byte-clean rather than carrying the source-side whitespace
variant) and removes the matched inner-hook entries from the source tier.
Idempotent — re-running after a clean migration finds nothing to move.

When the source or target lives outside the project root (e.g.
`--from=user`, which resolves to `~/.claude/settings.json`), `--apply`
prompts for confirmation; pass `--yes` to skip the prompt in scripts.

The `project_shared` tier is a separate question, and a separate flag.
`--to=project_shared` lands the entries in `.claude/settings.json`, which
your repository tracks, and `--from=project_shared` strips them back out of
it — both are changes your team will see in the next commit, so `--apply`
asks before doing either. At a terminal that is a prompt naming the file;
`--confirm-project-shared` answers it ahead of time, which is what a script
needs. `--yes` does not: it answers the host-write prompt only, and one run
can need both flags. A `project_shared` target is also scanned for secrets
with no force valve, since the rule would be published to everyone with repo
access. Migrating a secret-bearing rule *out* of the shared tier is still
allowed — that is the fix, not the leak.

`settings-migrate` moves entries between tiers of ONE project. To propagate
a single hook to ANOTHER project ("I want this guard hook in project B
too"), use the cross-project sibling:

```bash
mm context settings-copy --event PostToolUse --matcher "Edit|Write" \
    --to-project ~/work/project-b                                     # dry-run
mm context settings-copy --event PostToolUse --matcher "Edit|Write" \
    --to-project ~/work/project-b --apply --confirm-project-shared    # mutate
```

`--to-project` takes a `p-<sha12>` scope_id from `mm context projects list`
or a filesystem path. The copy writes the destination's canonical
`.memtomem/settings.json` (so the destination's own pushes keep the rule
alive) plus the destination-tier Claude settings file (`--to <tier>`,
defaulting to the resolved `hooks.target_scope`); Codex/Gemini/Kimi pick
the entry up on the destination's next
`mm context sync --include=settings` — the exact command is printed.
Because the destination canonical is git-tracked, `--apply` requires
`--confirm-project-shared` whenever the command would write changes,
and the privacy scan runs for every destination tier with no force valve.
Re-runs are idempotent no-ops; a same-matcher rule with different content
at the destination is skipped with the colliding entry named (never
duplicated). When several entries share `(event, matcher)`, disambiguate
with `--hook-command <substring>`.

Both `settings-copy` and `settings-migrate` reject the entire request before
writing when any related canonical, source-tier, or destination-tier file has
a non-string matcher. Fix every reported row before retrying; malformed user
rules are never rewritten or removed by these operations.

</details>

---

## Tool Usage Guidelines (Add to CLAUDE.md)

Add these instructions to your project's `CLAUDE.md` to tell Claude Code when to use memtomem tools.

```markdown
## Memory Tool Usage Guidelines

### Claude Code Built-in Memory (CLAUDE.md, MEMORY.md)
- Project rules, coding conventions, configuration guidelines
- Current conversation context, task progress
- Simple facts already in MEMORY.md

### memtomem (`mem_search`, `mem_index`, `mem_recall`)
- Project documents, ADRs, architecture document search
- Code pattern history, debugging records, decision records
- Detailed information beyond MEMORY.md's 200-line limit

### Principles
- Rules stated in CLAUDE.md → Follow as-is
- Something to find in project documents/history → `mem_search`
- Check recent work records → `mem_recall`

### Dual Memory Search (MEMORY.md + mem_search)
When users ask about past records or decisions ("previously", "what was decided", "what was it" etc.):
1. Check MEMORY.md (auto-loaded 200 lines) first
2. If absent or insufficient, use `mem_search` for semantic search
3. Synthesize both results in the response
```

---

## Usage Scenarios

### Scenario A: Optional Automation Pipeline

With `memtomem-automation` installed, retrieval and indexing run automatically.
This is the default, with quiet memory off.

```
User: "Refactor the auth middleware"

1. UserPromptSubmit hook auto-executes
   → mem_search("auth middleware refactoring") → 3 related previous decisions injected
2. Claude analyzes existing code and performs refactoring
3. Claude writes or edits source files → PostToolUse queues them for indexing
4. Claude saves key decisions via mem_add (agent-driven, not automated)
```

### Scenario B: Dual Memory Search -- Simultaneous MEMORY.md + mem_search

Claude Code's auto-memory only auto-loads the first 200 lines of MEMORY.md.
As a project grows, important information gets truncated.
**Adding the dual memory search principle to CLAUDE.md** ensures both sources are automatically checked.

Content to add to CLAUDE.md:
```markdown
## Memory Search Principle
When users ask about past records or decisions ("previously", "what was decided", "what was it" etc.):
1. Check MEMORY.md (auto-loaded 200 lines) first
2. If absent or insufficient, use `mem_search` for semantic search
3. Synthesize both results in the response
```

Conversation example:
```
User: "What was the caching strategy we decided on before?"

Agent:
1. Check MEMORY.md → Found some cache-related items ("Using Redis LRU")
2. mem_search("caching strategy decision") → Returns detailed decision record
3. Synthesize both results:
→ "MEMORY.md has 'Using Redis LRU' recorded, and according to the detailed record,
   the decision was for Redis Cluster + Local LRU 2-tier cache (2026-03-10)"
```

> **Key Point**: CLAUDE.md is auto-loaded at the start of every conversation, so stating the principle here
> enables dual search in all conversations without separate hooks.

### Scenario C: Project Document Indexing + Auto-Reference During Code Writing

```
User: "Implement endpoints based on the API design document"

Agent:
1. mem_search("API design endpoint spec") → Returns chunks from docs/api-spec.md
2. Generate code matching the spec
3. PostToolUse hook → Auto-indexes the generated file
→ "Previously created API" searchable in the next session
```

---

## Built-in Memory vs memtomem Comparison

| Feature | Claude Code Built-in | memtomem |
|---------|---------------------|---------|
| Semantic search | None (full loading or filename-based) | Hybrid search: keyword (BM25) + semantic (vector), fused with RRF |
| Auto memory | MEMORY.md 200-line limit | Unlimited semantic search |
| Hooks integration | Event emission only | Optional plugin for UserPromptSubmit, PostToolUse, and Stop flush |

*New to these terms? **BM25** is keyword search, **dense (vector)** is meaning-based search, and **RRF** (Reciprocal Rank Fusion) merges the two — see the [Reference glossary](../reference.md#glossary).*

---

## Frequently Asked Questions

**Q: Does CLAUDE.md or MEMORY.md go away?**
No. memtomem operates as separate MCP tools (`mem_search`, etc.) and coexists independently with the existing system. Continue using CLAUDE.md for project instructions as before.

**Q: Do hooks slow down Claude Code?**
Only the optional automation plugin installs hooks. Prompt search runs before Claude processes the prompt and has a five-second cap; failures are fail-open. With the plugin's quiet memory option on, a local lookup of saved notes replaces that search. Diagnostics are written under `${CLAUDE_PLUGIN_DATA}/hook.log`.

**Q: It doesn't work after changing `.mcp.json`.**
Restart Claude Code or use the `/mcp` command to reconnect to MCP servers. Old processes may be using cached modules.

**Q: Can the same content be stored in both auto-memory and memtomem?**
Yes. Auto-memory automatically extracts from conversations, while memtomem only handles explicitly indexed/added targets.

---

## Cross-runtime handoff

`/memtomem:handoff save` writes a compact project-local checkpoint that Codex
CLI or Kimi Code can resume from the same store. `/memtomem:handoff resume`
rechecks the stored commit and worktree summary against live Git before using
it. The workflow is explicit and sequential; it does not synchronize whole
chats or coordinate concurrent workers.

See [Cross-runtime sequential handoff](cross-runtime-handoff.md) for the
three-client installation and verification flow.

## Cross-runtime agent context with `mm context`

If you use Gemini CLI, its successor Antigravity CLI, or Codex CLI in the same repository, edit the shared files in `.memtomem/` and use memtomem to distribute them. Claude Code preserves the subagent fields `name`, `description`, `tools`, `model`, `skills`, and `isolation`. It drops only `kind` and `temperature`. If you use the supported fields, you can author your shared agents and skills in Claude Code.

```bash
# Mirror .memtomem/skills/<name>/SKILL.md to .claude/skills/, .gemini/skills/, .agents/skills/
mm context sync --include=skills

# Fan out .memtomem/agents/<name>.md to .claude/agents/, .gemini/agents/, .codex/agents/
mm context sync --include=agents

# Fan out .memtomem/commands/<name>.md to .claude/commands/*.md and .gemini/commands/*.toml
mm context sync --include=commands
```

Sub-agent conversions are lossy for non-Claude targets — Gemini drops `skills` + `isolation`, Codex additionally drops `tools`, `kind`, `temperature`. Slash commands fan out to **Claude + Gemini only** — Codex command fan-out is not implemented (Codex custom prompts are upstream-deprecated; use a skill for Codex command-like workflows). memtomem reports every dropped field; add `--strict` to fail if you need 1:1 fidelity. Run `mm context --help` for the full per-runtime field-drop matrix.

---

## Next Steps

- [Reference](../reference.md) — Complete feature reference
- [Configuration](../configuration.md) — All `MEMTOMEM_*` environment variables
