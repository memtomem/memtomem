---
name: memtomem-setup
description: Set up and verify a first memtomem memory source, or initialize this repository's project memory tier. Use for onboarding, choosing an index path, confirming that search works, or making project memory ready with `project`.
---

# Set up memtomem

Derive the memory source path, or `project` for this repository's project memory tier from the current user request.
If the request does not clearly specify the memory source path, or `project` for this repository's project memory tier, ask before calling a tool — and
in a non-interactive context (a subagent or scripted run with nobody to ask), do not
stall and do not guess: stop and report `insufficient_input` naming the missing memory source path, or `project` for this repository's project memory tier.
A request that does specify the memory source path, or `project` for this repository's project memory tier proceeds normally in either context.
If the request is `project` — make this repository's project memory tier ready, the
`project_local` tier that `handoff` and `harvest` write to — follow "Project memory tier"
below instead of steps 1–6. To index a directory that is itself named `project`, give it as
`./project` or as an absolute path.

1. Call `mem_status` and treat the default `provider=none` BM25-only configuration as healthy.
2. If status says memtomem is not configured, stop before indexing and give the exact terminal bootstrap command from the plugin README. Preserve project context by prefixing it with `cd <project-root> &&` when the setup is project-specific. Retry only after the user completes that explicit trust step.
3. Obtain an explicit notes or memory directory from the request; ask for one when absent.
4. Call `mem_index` on that path with `force=false` and `auto_tag=false`. This is a one-shot index and must not silently register a watcher root.
5. Choose a representative phrase from the indexed material and call `mem_search` to verify retrieval.
6. Report the effective DB path, indexed path, and first-success result. Mention embeddings only as an optional relevance enhancement.

Do not install Ollama, enable automation hooks, or edit host instruction files unless the user separately requests those actions.

## Project memory tier

Only `mm mem init` creates and registers this tier. Never create `.memtomem/` or anything in
it, never edit `.gitignore` or `~/.memtomem/config.json`, and never register the tier
through an MCP tool call — not when a step below fails, is refused, or goes unanswered. When
the command cannot run, the user runs it.

1. `mm mem init` takes no path: it uses the nearest directory, from its working directory
   upward, that holds `.git` or `pyproject.toml`. So the command runs only in a directory
   that itself holds `.git` (a file in a linked worktree, a directory otherwise), where that
   nearest directory is the working directory. Run `pwd -P` and `test -e .git`: the
   directory `pwd -P` printed is `<root>` when `test -e .git` exits 0. Git is not asked,
   because Git's answer can differ from this rule (`GIT_DIR`, `GIT_WORK_TREE`).
2. When `test -e .git` exits non-zero, do not change directory: stop, say that the tier needs
   the repository's root folder (the one that holds `.git`), and ask the user to run the
   command in their terminal from there.
3. Tell the user what the command may change: it creates `<root>/.memtomem/memories.local/`,
   appends memtomem's block to `<root>/.gitignore` (also on a later run when the block is
   missing), and adds that directory to `indexing.project_memory_dirs` in
   `~/.memtomem/config.json`, which every project on this machine shares. Then ask whether to
   run it, and wait for the reply. Run it only on a yes to that question; the request that
   started this workflow is not that answer. In a non-interactive context (a subagent or
   scripted run with nobody to ask), or when the user declines or does not answer, do not
   run it: stop and give the command. After the yes, run `pwd -P` once more in the shell that
   will run the command; if it no longer prints `<root>`, stop and give the command.

   ```bash
   uvx --python 3.12 --from 'memtomem[onnx]==0.7.15' mm mem init --scope project_local
   ```

   A user who already has the CLI installed can run `mm mem init --scope project_local`
   from the root instead.
4. If `uvx` is not available, the call is refused, or the command exits non-zero, stop: give
   the command for the user's terminal, and its output when it ran. Do not retry it and do
   not work around it.
5. Report the command's output as printed: it registers the tier, says
   `Already initialized: … Nothing to do.`, or says the directory was already registered and
   has been recreated. Then call `mem_status`, the only memtomem call in this section, and
   report the database path and `Project root:`. Look for a `Project sources` row that, with a
   leading `~` expanded, is `<root>/.memtomem/memories.local`; the active project's rows are
   listed first. The tier is ready for this session when that row is there and
   `Project root:`, with a leading `~` expanded and without a trailing ` (bound)`, is
   `<root>`. Otherwise report the command's result and the status result separately, say
   which check failed — the row is missing, the list was cut short, or the row is there but
   `Project root:` names another directory (give both paths) — and do not retry;
   restarting the MCP server is the user's decision.
6. `mem_status` cannot see duplicate MCP registrations. Tell the user to check them in the
   client's own MCP list, for example `/mcp` in Claude Code or `codex mcp list` in Codex CLI.
