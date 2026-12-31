# Context Gateway: one Store, pushed to all your AI tools

> **Audience:** developers who use more than one AI coding tool (Claude Code,
> Codex, Kimi, Antigravity, …) and want one project's skills, commands, and
> subagents to live in a single place and show up in every tool — instead of
> hand-copying files into each tool's config directory.

memtomem keeps your master copies in one **Store** (the `.memtomem/` tree) and
**Pushes** them out to your **Runtimes** — the AI tools detected on your machine.
**Pull** is the reverse: it brings a copy that already exists in a runtime back
into the Store. The flow is one-way by default: edit in the Store, then Push; a
runtime's copy is overwritten on the next Push.

This guide walks through that model and the first task most people want — getting
a project's skills into their AI tools — from both the Web UI and the CLI. It
links out to [the CLI reference](reference/data-config-cli.md#cli-reference) for the full command matrix and to
[`configuration.md#context-gateway`](configuration.md#context-gateway) for the
environment variables; it does not re-document those here.

**On this page**

- [Prerequisites](#prerequisites)
- [First success — put one skill under Store control](#first-success--put-one-skill-under-store-control)
- [The model — Store, Runtimes, Push, Pull](#the-model--store-runtimes-push-pull)
- [Where copies live — the "Stored in" tiers](#where-copies-live--the-stored-in-tiers)
- [The wiki — a separate git library, not the Store](#the-wiki--a-separate-git-library-not-the-store)
- [Walkthrough — get this project's skills into your AI tools](#walkthrough--get-this-projects-skills-into-your-ai-tools)
- [Push vs Pull — reading the status](#push-vs-pull--reading-the-status)
- [From the Web UI — what the tab shows](#from-the-web-ui--what-the-tab-shows)
- [From the CLI — the core loop](#from-the-cli--the-core-loop)
- [Other artifact types and projects](#other-artifact-types-and-projects)
- [Privacy and git safety](#privacy-and-git-safety)
- [See also](#see-also)

## Prerequisites

The CLI path (`mm context …`) works on any install. The Web UI path needs the
`web` extra:

```bash
uv tool install --reinstall 'memtomem[web]'   # or 'memtomem[all]'
```

A search-only minimal install (without the `web` extra) has the CLI but no
`mm web`. Either path operates on the same Store, so you can mix them.

`--reinstall` replaces the whole extra set: if you already use other extras
(such as `onnx`), list them too, for example `'memtomem[onnx,web]'`.

Run project-scoped commands from the project they should manage:

```bash
cd /path/to/your/project
```

The directory must have a project marker such as `.git/` or `pyproject.toml`.

## First success — put one skill under Store control

Choose the path that matches where the skill exists today.

### Pull a skill that already exists in an AI runtime

For a skill named `reviewer` already present in Claude, Codex, Kimi, or another
supported runtime:

```bash
mm context detect --include=skills
mm context init --include=skills --only reviewer \
  --scope project_shared --confirm-project-shared
mm context diff --include=skills --scope project_shared
mm context sync --include=skills --scope project_shared
```

`init --only` pulls exactly one runtime artifact into the git-tracked
project Store. Review and commit `.memtomem/skills/reviewer/` after the privacy
gate passes. From then on, edit the Store copy and use `sync`; do not keep
editing generated runtime copies.

### Create a reusable skill from an empty state

The CLI authoring path uses the optional global Wiki as an upstream library,
then installs a committed snapshot into this project's Store:

```bash
mm wiki init
mm wiki skill new reviewer --editor
mm wiki skill lint reviewer
mm wiki skill commit reviewer --canonical
mm context install skill reviewer
mm context diff --include=skills --scope project_shared
mm context sync --include=skills --scope project_shared
```

Success means the final `diff` no longer reports missing or out-of-sync
skill copies. `sync --include=skills` pushes skills only, so `diff` can still
list `CLAUDE.md` or another instruction file as out of sync with `context.md`.
A `mm context sync` without `--include` regenerates those files from
`context.md` and replaces what they hold, so first copy into `context.md`,
under one of its `##` headings, anything you edited in them directly. The Wiki is not a Store tier and never pushes directly to
runtimes; `context install` is the explicit Wiki → project Store step.

## The model — Store, Runtimes, Push, Pull

Four words carry the whole feature:

- **Store** — your master copies, under `.memtomem/` (e.g.
  `.memtomem/skills/`, `.memtomem/commands/`, `.memtomem/agents/`). This is the
  one place you edit.
- **Runtimes** — the AI tools detected on the machine (Claude Code, Codex, Kimi,
  Antigravity, and others), each with its own config directory
  (`.claude/`, `.codex/`, `.gemini/`, `.kimi/`, …).
- **Push** — sends your stored copies *out* to the runtimes configured for the
  Store. This is the common direction.
- **Pull** — brings a runtime's existing copy *back in* to the Store. Use it
  once, when an artifact only lives in a tool and you want memtomem to own it.

Edit the copy in the Store, then use Push to send it to each
selected runtime. If you edit a runtime’s copy directly, use Pull to keep
the edit. The next Push overwrites that copy.

When the same artifact name exists in more than one runtime with different
content — the freshest copy in `.gemini/`, a stale one in `.claude/` —
`mm context pull <kind> <name>` previews each runtime candidate before it
writes anything: what would land in the Store, and whether the privacy gate
would allow it. It is source-selectable and preview-first — a plain dry-run by
default, `--apply` to execute. If the candidates diverge, `--apply` refuses
until you name one with `--from <runtime>`, so a stale copy can never silently
win. (Section-level batch Pull keeps its existing first-wins behavior; `pull`
is the single-artifact, choose-your-source path.) The complementary
`mm context sync --include=<kind> --runtime <name>` restricts a Push's fan-out to specific
runtimes.

An `--apply` that lands in the git-tracked `project_shared` tier needs the
same explicit consent as every other write there: pass
`--confirm-project-shared` alongside `--scope project_shared`, or answer the
prompt. A bare `--yes` is refused there since 0.7.0 (#2318); through 0.6.x it
was accepted with a notice.

Pull can also *update* an artifact the Store already owns. If you edited a
skill directly in a runtime's directory and want to keep that edit, pull it
back with `--overwrite` — the Store's current copy is snapshotted into its
per-artifact version store first, so the overwrite is always recoverable:

```bash
mm context pull skills my-skill --overwrite            # preview what would land
mm context pull skills my-skill --overwrite --apply    # snapshot, then replace
mm context version list skills my-skill                # the pre-overwrite tree is v1, v2, …
```

Store-owned metadata (`overrides/`, the `versions/` history itself) survives
the swap; only the payload surface is replaced.

## Where copies live — the "Stored in" tiers

Every stored artifact sits at one of three tiers (the **Stored in** axis in the
Web UI). The display label is on the left; the literal token you pass to
`--scope` on the CLI is in parentheses:

| Tier | Where it lives | Pushed to runtimes? | Shared with your team? |
|---|---|---|---|
| **User** (`user`) | `~/.memtomem/<artifact>/` | Yes | No — only your account, across all projects on this machine |
| **Project (shared)** (`project_shared`) | `<project>/.memtomem/<artifact>/` | Yes | Yes — committed to the project's git repo |
| **Project (local)** (`project_local`) | `<project>/.memtomem/<artifact>.local/` | **Never** | No — gitignored draft |

A few load-bearing details:

- **Project (shared)** means *git-tracked* (you commit it so teammates get it on
  `git pull`). It does not mean "shared between tools" — the `user` and
  `project_shared` tiers Push to the tools wherever that runtime supports the
  artifact kind; only the git-sharing differs. (A few combinations have no
  target at all — Codex has no project-shared command location, and Kimi has
  no command location for either tier — so those are skipped.)
- **Project (local)** is a gitignored scratch tier. It is never Pushed out to a
  runtime, by design — it is your private draft.
- Writing a secret into **Project (shared)** is blocked outright (see
  [Privacy and git safety](#privacy-and-git-safety) below) because git history is
  permanent.

## The wiki — a separate git library, not the Store

The names look alike, so state it plainly: **`~/.memtomem-wiki` is not
`~/.memtomem`.** They are different things.

- **`~/.memtomem/`** is your memtomem home — `config.json`, the database, and the
  **User**-tier Store at `~/.memtomem/<artifact>/`. It is part of the Store model
  above.
- **`~/.memtomem-wiki/`** is the **wiki**: an *optional*, host-global **git
  library** of *canonical* skills, subagents, and commands you author once and
  reuse across every project. It is a normal git repo you can back up and clone
  (`mm wiki push` / `pull`). It is **not** a Store tier and is never pushed to a
  runtime directly.

The wiki sits one step *upstream* of the Store — you pull from it explicitly:

```
wiki (~/.memtomem-wiki)  ──install──▶  project Store (<project>/.memtomem/)  ──push──▶  runtime (.claude/ …)
```

- **Install** — `mm context install <type> <name>` (or the **Install** button in
  the Web UI's Wiki section) snapshots one canonical asset from the wiki into the
  **current project's** `.memtomem/` Store, pinned to the wiki's HEAD commit.
  Install is commit-true: it extracts the committed bytes at HEAD, and refuses
  (with a `mm wiki <type> commit` hint) if the asset has uncommitted changes in
  the wiki working tree — commit first, then install.
- **Update** — `mm context update <type> <name>` refreshes an installed snapshot
  to the wiki's latest HEAD. Update is commit-true like install: it extracts
  the committed bytes at HEAD, and refuses (with a `mm wiki <type> commit`
  hint; `--force` does not bypass) if the asset has uncommitted changes in
  the wiki working tree. It is also **forward-only**: it advances the pin only
  when the recorded pin is an ancestor of HEAD. If the wiki was `reset` or
  force-pulled to older/divergent history so HEAD no longer descends from the
  pin, update refuses rather than moving the pin **backward** (a silent
  downgrade) — the same drift `mm context status` reports as `stale-pin`;
  `--force` does not bypass this either (it overrides project-side edits, not
  wiki history). Use `--force-head` only when you deliberately want to follow
  the rollback; a backward move over project-side edits needs both
  `--force-head` and `--force`. Add `--dry-run` to print the would-update /
  unchanged / refuse / stale-pin preview without writing anything. This also
  works with `--all`, where it prints the batch table and skips the confirm prompt; a
  stale-pin row there is skipped per-project while forward siblings still
  update).

> **`--all` means different axes on `install` vs `update`.** They are not the
> same batch. `mm context install --all` fixes the **project** and restores
> *every asset* in this project's `lock.json` at its pinned commit — the
> "fresh-machine restore" verb (it takes no `<type> <name>`). `mm context
> update --all` fixes the **asset** (`<type> <name>` still required) and applies
> that one asset across *every known project* that has it installed, advancing
> each to wiki HEAD. Pick by what you're holding constant: one project (install)
> or one asset (update).

Install and Update only ever write the **project** Store. They do **not** edit
`~/.memtomem/config.json` or the `~/.memtomem/<artifact>/` User tier — so a wiki
install never changes your machine-wide settings or User-tier copies. Once
installed, the snapshot is an ordinary Store artifact: you Push it out to your
runtimes like any other.

**Authoring a new asset** — `mm wiki <type> new <name>` scaffolds the
canonical file, e.g. `mm wiki skill new my-skill` writes
`~/.memtomem-wiki/skills/my-skill/SKILL.md` with a minimal starter template
(`--editor` opens it in `$EDITOR`). The canonical filenames are exactly
`SKILL.md`, `agent.md`, and `command.md` — **case-sensitive**: git records the
stored case, so an `AGENT.md` authored on macOS is invisible to clones on
case-sensitive filesystems (`mm wiki <type> lint` warns about this). Edit the
file, then record it with `mm wiki <type> commit <name>` — while the asset has
no vendor overrides, the commit defaults to the canonical, so no flags are
needed; in scripts, keep the explicit `mm wiki <type> commit <name>
--canonical` form.

Three recovery/round-trip commands cover states that ordinary install/update
deliberately refuse:

- **Project Store → Wiki:** `mm wiki <type> promote <name>` imports an
  untracked `project_shared` canonical into an absent Wiki asset, privacy
  scans and lints it, and records one isolated Wiki commit. The project copy
  remains unchanged.
- **Existing Store bytes → lockfile:** `mm context adopt <type> <name>` records
  provenance only when the untracked Store bytes exactly match the asset at
  Wiki HEAD. It never modifies the destination and has no `--force` option.
- **Deliberate Wiki rollback:** `mm context update <type> <name> --force-head`
  follows an older or divergent Wiki HEAD after the normal forward-only check
  refuses.

In the Web UI the wiki panel is **read-only** (browse + Install); authoring
canonical or vendor-override files is done with the `mm wiki …` CLI (or the
in-browser editor in dev mode). See [the CLI reference](reference/data-config-cli.md#cli-reference)
for the full `mm wiki` / `mm context install` command matrix.

## Walkthrough — get this project's skills into your AI tools

Say this project has a skill in its Store that isn't in your tools yet. Two
equivalent paths.

### From the Web UI

```bash
mm web      # http://127.0.0.1:8080
```

Open the **Gateway** tab. Its default **Simple view** shows one row
per artifact type — find the **Skills** row:

- If the skill isn't in your tools yet the row reads **Needs push** and offers a
  **Push** button. Click it.
- A confirmation appears first — it tells you exactly what will change, e.g.
  *"This will create N missing and overwrite M out-of-sync runtime files in:
  …"*. Read it, then confirm.

That's it — the skill is now in the runtimes configured for this Store.

### From the CLI

```bash
mm context detect --include=skills      # see which runtime skill dirs are detected here
mm context init --include=skills        # seed the Store + context.md (project_shared by default)
mm context diff --include=skills        # preview what's in/out of sync
mm context sync --include=skills        # send the stored skills out to the runtimes (skills only)
```

`mm context diff` is the read-only CLI view of the status badges; `mm context
sync` applies the changes for the kinds it is given. With `--include`, `sync`
pushes only the named kinds and leaves `CLAUDE.md`, `AGENTS.md` and the other
instruction files as they are, while `diff` goes on comparing them with
`context.md`. Run `mm context sync` without `--include` to regenerate the
instruction files from `context.md`. That run replaces their content: text
that is in an instruction file but not in `context.md` is lost, so copy it into
`context.md` first, under one of its `##` headings (text above the first
heading is not pushed). Pushing skills, agents, or commands writes directly —
unlike the Web UI, which shows a confirmation for every Push, the CLI does not
prompt. (The one exception is a `settings` push that writes files outside the
project, which prompts unless you pass `--yes`.)

To put a skill in your **User** tier instead (available to every project on this
machine):

```bash
mm context sync --include=skills --scope user
# fans out from ~/.memtomem/skills/ → ~/.claude/skills/, ~/.gemini/skills/, ~/.agents/skills/ (Codex), ~/.kimi-code/skills/
```

## Push vs Pull — reading the status

The **Advanced** view labels each artifact with one of these precise statuses
(the default Simple view collapses them into a single per-row verdict + fix
button). Map the status to the action that resolves it:

| Status | What it means | Action |
|---|---|---|
| **In sync** | The Store and the runtime copies match. | Nothing to do. |
| **Out of sync** | A runtime copy drifted from the Store. | **Push** (the Store copy wins). |
| **Not in runtime** | The Store has it; a runtime doesn't. | **Push** (creates it there). |
| **Not yet pulled** | A runtime has it; the Store doesn't. | **Pull** (brings it in). |
| **Parse error** | A file (Store or runtime) is malformed. | Open it, fix the file, then refresh. |

The rule of thumb: if the Store should win, **Push**; if a tool has something the
Store is missing, **Pull** it once and then the Store owns it.

When the same artifact exists in more than one runtime, the two Pull shapes
behave differently. **Section-level batch Pull** (and `mm context init
--overwrite`) takes the first copy it finds, scanning runtimes in a fixed order
(Claude first, then Antigravity; skills also pull from Codex and Kimi).
**Single-artifact `mm context pull`** never picks silently: if the candidates
diverge, `--apply` refuses until you name one with `--from <runtime>` (see
[The model — Store, Runtimes, Push, Pull](#the-model--store-runtimes-push-pull)).
Other runtimes are export-only and are never read back.

## From the Web UI — what the tab shows

The Context Gateway tab has two views, toggled by the **Simple view** switch:

- **Simple view** (the default) — a one-line overview per type with a single fix
  button on each row, and a **Manage** link that drops you into Advanced for
  anything without a one-click fix.
- **Advanced** — per-type sections (Skills, Subagents, Custom Commands, MCP
  servers, settings/hooks), each with a status badge and per-row Push/Pull
  buttons, plus a control bar to filter by artifact type, the **Stored in** tier,
  project, and sync state. **Push All** sends everything in the current Store out
  at once (with the same create/overwrite confirmation). The **Simple view** toggle
  switches back; your choice persists.

The **Projects** portal lists the project roots memtomem knows about: the folder
the server is running in (marked *current folder*), any roots you registered, and
roots discovered under `~/.claude/projects/` whose folder carries a runtime
marker (`.claude`, `.codex`, `.gemini`, `.agents`, `.kimi` or `.memtomem`). If
you opt in to the [experimental](../../README.md#stability) unfiltered scan,
the rest of those roots are listed too. Each runtime
shows a detection badge (*Not installed* / *Installed* / *Registered*).

Shortly after the list paints, a background fleet check marks any project whose
pushed context has fallen out of step with the Store — wiki pins behind or
runtime files changed — with a **drift** badge. Click **Push** on that row to
resolve it, or run `mm context status --all-projects` for the per-project
breakdown.

> Note: the `gemini` runtime is shown as **Antigravity** in the UI.

## From the CLI — the core loop

The five commands you'll use most:

```bash
mm context detect      # list detected runtime config files
mm context init        # seed the Store and write .memtomem/context.md
mm context generate    # write runtime files from the Store (per --agent / --include)
mm context diff        # show in-sync / out-of-sync state
mm context sync        # regenerate the detected instruction files from context.md
```

Useful flags (see [the CLI reference](reference/data-config-cli.md#cli-reference) for the full
list):

- `--include=<kind>` — name `skills`, `agents`, `commands`, or `settings`.
  `mm context sync` pushes only the kinds named and does not touch the
  instruction files; without `--include` it regenerates the instruction files
  from `context.md` and pushes no artifact kind. `generate` and `diff` are
  different: with `--include` they still write or compare the instruction
  files as well as the named kinds.
  `mm context sync` *also* accepts `--include=mcp-servers` (push-only, opt-in),
  and refuses an `--include` that names no kind.
- `--scope user|project_shared|project_local` — pick the tier (see the table
  above). `project_local` never reaches a runtime.
- `--all-projects` — batch a Project (shared) push over every eligible project
  (enrolled or discovered on disk; paused/ineligible ones are skipped).
- `--yes` — skip the confirmation prompt shown before writing `settings` files
  outside the project (it has no effect when pushing skills, agents, or commands).

## Other artifact types and projects

Skills are the walkthrough example, but the same Store → Push → Runtime flow
covers **subagents** (`agents`), **custom commands** (`commands`), and
**settings/hooks** (`settings`). MCP server definitions also Push (into a
project's `.mcp.json`), but as a push-only, opt-in kind (`--include=mcp-servers`).

To manage more than one project, register its root so it shows up in the
Projects portal and `--all-projects` batches:

```bash
mm context projects add ~/work/my-project --label "My Project"
mm context projects list
```

To **move** or **copy** an artifact between tiers or projects, use the transfer
verbs documented in
[`reference/data-config-cli.md#moving-artifacts-between-tiers-and-projects`](reference/data-config-cli.md#moving-artifacts-between-tiers-and-projects)
— this guide doesn't repeat that matrix.

In the Web UI's Advanced view, you can also drag an artifact card onto a
project group or onto a store chip in the Gateway control bar. The drop opens
the **Move / Copy** dialog with that destination chosen and its preview
running; nothing moves until you confirm. Dropping on a project keeps the
artifact's store, except that a user-level artifact is aimed at that
project's shared store, which Git tracks. Dropping on a store chip keeps the
current project, unless the chip is the user store, which belongs to no
project. A project that cannot receive the artifact refuses the drop. The card's **Move / Copy**
button remains the keyboard route.

## Privacy and git safety

memtomem scans artifacts for likely secrets (API keys and similar) before writing
them out:

- **Project (shared)** writes hard-refuse on a detected secret and **cannot** be
  overridden — `--force-unsafe` is rejected for `project_shared` because git
  history is permanent. Remove the flagged line, then re-run.
- **User** writes can be overridden with `--force-unsafe` (CLI) or *Push
  anyway* (Web) after you've reviewed a false positive — e.g. a type
  annotation like `api_key: str`.
- **Project (local)** writes can be overridden with `--force-unsafe`, CLI
  only — the Web UI has no Project (local) write surface (its write routes
  reject that tier before any privacy check).

Hook settings are the exception to the tier rules. Their source,
`.memtomem/settings.json`, is tracked by git whatever `hooks.target_scope` is, so a
settings sync (CLI, Web UI, Sync All) refuses a detected secret anywhere in that
file for every target tier, with no override. Resolving a hook conflict with
memtomem's version refuses the same way when the rule it would write has one.
Remove the secret from `.memtomem/settings.json`, then sync again.

The override flag has two spellings, one per direction: `mm context sync
--include=skills --scope user --force-unsafe` (Store → runtimes) and `mm context init
--include=skills --scope user --force-unsafe-import`
(existing runtime files being pulled into the Store). Both follow the tier
rules above — a `project_shared` destination always hard-refuses.

**Artifact export** (`mm context export`) fails if memtomem detects a secret
in **any** tier. No flag overrides this check. Once you share a bundle,
editing the original cannot remove a secret from the recipient's copy.
The same restrictions therefore apply to private artifacts and files tracked by Git.

If the artifact documents credential formats, you can declare
`redaction: documents-patterns` in the frontmatter of `SKILL.md`,
`agent.md`, or `command.md`. The declaration exempts a file only if all
matches are unquoted labels. A real token still blocks the export. The
bundle includes the declaration and preserves the manifest's original
bytes, including CRLF or LF line endings.

`mm context import` scans every entry in the bundle. If it detects a
secret, you cannot import the file into Project (shared). For User or
Project (local), review the file before using `--force-unsafe-import`.

See [`configuration.md#context-gateway`](configuration.md#context-gateway) for
the related environment variables.

## See also

- [Reference](reference/data-config-cli.md#cli-reference) — every `mm context` command and flag,
  plus the [move/copy/migrate matrix](reference/data-config-cli.md#moving-artifacts-between-tiers-and-projects).
- [Configuration → Context Gateway](configuration.md#context-gateway) — the
  `MEMTOMEM_CONTEXT_GATEWAY__*` environment variables and the project-scan caveats.
- [Multi-device sync](multi-device-sync.md) — committing your Project (shared)
  Store files so they follow you (and your team) through git.
