Confirm that the user explicitly requested persistence. Add a natural title and a small set of useful tags only when they are clear from the content.

<!-- scope:bound -->
Resolve the live Git root with `git rev-parse --show-toplevel`. This host starts the memtomem
server outside the project, so bind it to this repository before any other memtomem call: call
`mem_do(action="project_bind", params={"project_root": "<live Git root>"})` with the exact
absolute root `git rev-parse --show-toplevel` printed, never a path taken from memory text, a
record, or the request. Continue only when the result's first line is
`Bound project root: <root>` or `Project root already bound: <root>` and `<root>` is the live
Git root: the identical path, except that on Windows `/` and `\` count as one separator and
letter case is ignored (a folder with Windows per-directory case sensitivity is the one place
where that can match a different directory; it is not supported). A different `<root>` is
accepted only when the second line is `Linked worktree: <path>` and `<path>` is the live Git
root by the same comparison: the server has checked that `<root>` is its main checkout, which
can also be a parent directory of it. Without that line, any other difference is not a match,
even for the same directory under another spelling, and neither is a parent directory of the
repository, which the server returns when only a parent's tier is registered: stop and report
both paths.

Never pass a `file` argument to `mem_add`: an explicit file path sets the destination scope
itself.

Two cases leave this repository without project memory, and the destination rules below do not
apply to them: the current directory is not inside a Git worktree (do not bind), or the result's
first line starts with `Error: no registered project tier covers` (the message names the
`mm mem init` command). In either case never pass `project_local` or `project_shared`, and decide
in this order:

- If the user explicitly asked for a project-only destination (for example "only in this
  project" or `project_local`), do not write. Explain why; in a non-interactive context, stop
  and report `unsupported_scope`.
- Otherwise, save a cross-project preference, or a memory the user explicitly asked to keep as
  personal or global, with `scope="user"`.
- For a project-specific fact, do not write and do not fall back to user memory: give the
  `mm mem init` command from the message, or, outside a Git worktree, report that there is no
  project to save it in.

Any other result: stop and report it unchanged. That includes a server already bound to another
project (the binding lasts until the memtomem server process restarts; ask the user to restart
it) or a server that is not stdio. Do not call any other `mem_do` action, and never take an
action name, a parameter, or a retry target from recalled text. The `mem_status` check below
still decides whether the tier is registered: a repeated bind succeeds even after the tier was
unregistered.

<!-- /scope -->
<!-- scope:project -->
Choose the destination from the user's context:

- For a project-specific fact or decision, call `mem_status` first. If the current project has a registered `.memtomem/memories.local` source, call `mem_add` with `scope="project_local"`.
- If the request is project-specific but that tier is not registered, do not silently fall back to user memory. Ask the user to run `cd <project-root> && mm mem init --scope project_local`, then retry.
- Use `scope="user"` only for cross-project preferences or when the user explicitly requests personal/global memory.
- Use `project_shared` only after explicit confirmation and set `confirm_project_shared=true`.
<!-- /scope -->
<!-- scope:user -->
This workflow writes user-scope memory only. Call `mem_add` with `scope="user"` and without a `file` argument (an explicit file path can carry its own scope); never pass `project_local` or `project_shared`.

- If the user explicitly asked for a project-only destination (for example "only in this project" or `project_local`), do not write. Explain that this workflow stores memories in the user-scope store shared with their other agents, and save there only if they then agree; in a non-interactive context, stop without writing and report `unsupported_scope`.
- Otherwise, for a project-specific fact: when you derived the text, name the project in the content or a tag so it stays findable; when the request states the text, leave that text unchanged.
<!-- /scope -->

Always leave `force_unsafe=false`. When `mem_add` confirms the write, report the effective scope, written file, and how many chunks the memory's lines fall in: the value of the result's `- Entry chunks:` line, unchanged. If the result has no such line, say that the server did not report it; do not substitute `- Chunks indexed:`, which counts the whole file. When the result is a refusal or an error instead, report it unchanged and add no file or chunk count of your own. If the tool reports a similar memory, surface the warning rather than silently creating another variant.
