# Contributing to memtomem

Thank you for your interest in contributing to memtomem!

## Your first contribution

1. Pick an issue labelled
   [`good first issue`](https://github.com/memtomem/memtomem/labels/good%20first%20issue).
   Each one names the files to change, what to test, and the test file to run.
2. Comment on the issue to claim it. You don't need to be assigned: the
   comment is the claim. If someone has already claimed it, or an open pull
   request will already close it, pick another one. When there is such a pull
   request, a bot comments on the issue with its number, once per issue, so
   look for that comment too.
3. Set up with [Development Setup](#development-setup). While you work,
   running only the test file the issue names is enough; before you open the
   pull request, run the checks in
   [Pull Request Guidelines](#pull-request-guidelines).
4. Open the pull request. On your first one the CLA bot asks you to sign,
   once per account (see
   [Contributor License Agreement](#contributor-license-agreement-cla)).
   Until you have had a commit or pull request merged into this repository,
   GitHub also holds each CI run on your pull requests until a maintainer
   approves it. That hold is GitHub's rule for first-time contributors, not
   a review verdict.
5. After your first pull request, issues labelled
   [`help wanted`](https://github.com/memtomem/memtomem/labels/help%20wanted)
   are the next step: they are larger, and some need a browser test.

Everyone taking part is expected to follow the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Development Setup

```bash
# Clone
git clone https://github.com/memtomem/memtomem.git
cd memtomem

# Install (requires Python 3.12+ and uv)
uv sync

# Run tests
uv run pytest -m "not ollama"          # skip Ollama-dependent tests
uv run pytest                          # full suite (requires running Ollama)

# Lint and format (same paths CI checks)
uv run ruff check packages/memtomem/src packages/memtomem/tests packages/langchain-memtomem/src packages/langchain-memtomem/tests packages/memtomem-hermes-memory/*.py tools examples/onboarding/slateharbor/*.py examples/workflows/*.py examples/serial-novel/*.py --fix
uv run ruff format packages/memtomem/src packages/memtomem/tests packages/langchain-memtomem/src packages/langchain-memtomem/tests packages/memtomem-hermes-memory/*.py tools examples/onboarding/slateharbor/*.py examples/workflows/*.py examples/serial-novel/*.py

# Type check
uv run mypy packages/memtomem/src packages/langchain-memtomem/src
```

## Project Structure

- `packages/memtomem/` — Core: MCP server, CLI, web UI, search, storage, indexing
- `packages/memtomem-claude-plugin/` — Claude Code plugin: exact-pinned MCP server and slash-command workflows
- `packages/memtomem-claude-automation-plugin/` — optional Claude Code hooks plugin (prompt search, write-time indexing, opt-in quiet memory)
- `plugins/memtomem/` — Codex plugin
- `packages/opencode-memtomem/` — OpenCode npm plugin
- `packages/memtomem-kimi-skills/` — Kimi Code skill bundle (not a plugin)
- `packages/memtomem-hermes-plugin/` — Hermes Agent portable plugin (user scope: MCP server + six workflow skills)
- `packages/memtomem-antigravity-plugin/` — Antigravity CLI (`agy`) plugin (MCP server + six user-scope workflow skills + three project workflows that bind the server with `mem_project_bind`)
- `packages/memtomem-cursor-plugin/` — Cursor plugin (the Antigravity skill set, with the explicit-only workflows marked `disable-model-invocation`; the repo-root `.cursor-plugin/marketplace.json` lists it)
- `packages/memtomem-openclaw-bundle/` — OpenClaw plugin bundle in the Codex bundle format (the Hermes user-scope skill set and launch line; `openclaw.plugin.json` carries the ClawHub name and category)
- `packages/langchain-memtomem/` — `langchain-memtomem`: a LangGraph `BaseStore` whose query search runs the memtomem pipeline in an index the store owns (ADR-0042); second workspace member, own version line
- `packages/memtomem-hermes-memory/` — Hermes Agent memory provider `memtomem-memory` (recall on eligible user turns, plus optional mirroring of Hermes's built-in memory with `mirror_writes`, through Hermes's own memtomem MCP connection; standard library, Python 3.11+)
- `packages/memtomem-plugin-assets/` — shared plugin contract (`contract.toml`) and workflow sources rendered into the plugins by `tools/render_plugin_assets.py`

The STM proxy gateway lives in a separate repository: [memtomem/memtomem-stm](https://github.com/memtomem/memtomem-stm).

## Pull Request Guidelines

1. Create a feature branch from `main`
2. Keep changes focused — one feature or fix per PR
3. Add tests for new functionality
4. Ensure `uv run ruff check packages/memtomem/src packages/memtomem/tests packages/langchain-memtomem/src packages/langchain-memtomem/tests packages/memtomem-hermes-memory/*.py tools examples/onboarding/slateharbor/*.py examples/workflows/*.py examples/serial-novel/*.py` and
   `uv run ruff format --check packages/memtomem/src packages/memtomem/tests packages/langchain-memtomem/src packages/langchain-memtomem/tests packages/memtomem-hermes-memory/*.py tools examples/onboarding/slateharbor/*.py examples/workflows/*.py examples/serial-novel/*.py` pass
5. Ensure `uv run pytest -m "not ollama"` passes
6. Write a clear commit message describing the "why"
7. Sign the CLA on your first pull request (see below)

### Pull requests that report observed behavior

Some issues ask for a measurement: how another host, a client, or an
environment actually behaves (which servers it starts, what environment a
process receives, what a command prints). For a pull request whose purpose is
to establish or correct such a claim, the evidence is the contribution:

- Post the raw output of the run in the pull request conversation: the
  configuration you used, the commands you ran, and their output (logs,
  process listings, environment dumps), plus the version and platform.
  Placeholders, example output, or output reconstructed from documentation are
  not evidence.
- Redact secrets before you post: API keys, tokens, passwords, and private
  paths or data. Replace each value with a visible marker such as
  `[REDACTED]` and keep the variable name, so the output still shows what was
  present. To show whether a variable reaches a process, set a throwaway
  value rather than a real secret. Change nothing else in the output.
- Keep the evidence out of the files you change. User-facing docs state the
  measured fact and the version it was measured on, not the transcript.
- When a result disagrees with the upstream documentation, say so and show the
  output that disagrees. Don't adjust the result to match the docs, or the docs
  to match the result, without a run that shows it.

Before merging, and before approving a CI run when GitHub requires that
approval, a maintainer checks each measured claim against the posted output.
Claims without output behind them are removed or the pull request is closed.

## Browser tests for the web UI

Web UI changes that touch JS interaction (event handlers, i18n, SSE
consumers, DOM mutators) get a Playwright-driven browser test under
`packages/memtomem/tests/web/`. The harness is wired so adding a test is
the path of least resistance — see existing files like
`test_memory_dirs_chunk_progress.py` and `test_settings_hooks_*.py` for
ready-made templates (issue #660).

`test_visual_regression.py` compares each prod tab with a PNG baseline in
`packages/memtomem/tests/web/screenshots/`. When a UI change is meant to alter
how a tab looks, regenerate the baselines, look at the changed PNGs, and commit
them with the change:

```bash
MEMTOMEM_UPDATE_SCREENSHOTS=1 uv run pytest packages/memtomem/tests/web/test_visual_regression.py -m browser
```

If only CI reports a difference, the browser job uploads the actual screenshots
and diff masks as the `screenshot-diffs` artifact.

### Static asset cache keys

Every production JavaScript and CSS file under
`packages/memtomem/src/memtomem/web/static/` has a numeric `?v=N` cache key in
either `static/index.html` or the generated `/api/docs` HTML in `web/app.py`.
`web/cache-versions.json` binds that public version to the SHA-256 of the
exact bytes. The default test suite checks the shipped files, both HTML
surfaces, and the manifest in both directions, so changing an asset without a
new cache key fails locally and in CI.

After editing or replacing a JS/CSS asset:

1. Increment its `?v=N` reference by exactly one in `index.html` or `app.py`.
2. Append the new version/digest binding with the guarded updater. It refuses
   to overwrite a digest already bound to the same public version.
3. Run the focused contract test:

```bash
uv run python tools/update_static_asset_cache_versions.py --write
uv run pytest -q packages/memtomem/tests/web/test_static_asset_cache_versions.py
```

`mm web` (prod mode) serves a `?v=N` URL as `immutable` for a year when `N`
names the bytes on disk, so a browser that loaded the page before you edited
an asset keeps the old copy until the key changes. While iterating on an asset,
run `mm web --dev` (always `no-cache`) or bump the key.

The updater never edits the HTML carrier for you: the cache-key change remains
an intentional, reviewable step. Keep prior version/digest rows in the
manifest. For a removed asset, remove its manifest entry explicitly; for a new
asset, start at `v=1` and let the updater add its first binding.

Locale JSON is outside this contract because `i18n.js` fetches it with
`cache: 'no-store'`; the test pins that exclusion. HTML carriers, the favicon,
runtime OpenAPI JSON, license/README files, source-map comments, and CSS `data:`
URLs are not cacheable JS/CSS files. Vendored JS/CSS is included here and must
also follow the supply-chain update procedure in `web/static/vendor/README.md`.

### Running

```bash
# One-time setup — Chromium download is ~150 MB and opt-in, so it's not
# part of the default ``uv sync``.
uv run playwright install chromium

# Run the browser suite.
uv run pytest packages/memtomem/tests/web/

# Run everything; tests carrying ``@pytest.mark.browser`` auto-skip when
# pytest-playwright or Chromium aren't available, so the full suite
# stays green on contributor laptops that haven't run the install
# above (see ``_playwright_browser_unavailable`` in
# ``packages/memtomem/tests/conftest.py``; the skip reason names the error).
uv run pytest -m "not ollama"

# Make a Chromium that cannot launch an error instead of a skip, as the
# CI ``browser`` job does.
MEMTOMEM_TEST_REQUIRE_BROWSER=1 uv run pytest packages/memtomem/tests/web -m browser
```

### Harness shape

* **Test marker:** every browser test sets ``pytestmark =
  pytest.mark.browser`` so the auto-skip in
  ``packages/memtomem/tests/conftest.py`` engages cleanly when the
  Chromium binary isn't installed.
* **Server fixture:** ``packages/memtomem/tests/web/conftest.py`` spins
  a real ``uvicorn`` server in a background thread against
  ``create_app(lifespan=None, mode="prod")``. ``lifespan=None`` is
  load-bearing — without it the storage / privacy-scan startup tasks
  fire and the suite needs a real DB.
* **Network stubs:** ``install_default_stubs(page)`` (same conftest)
  registers a permissive catch-all on every ``/api/**`` endpoint that
  returns ``{}``. Each test overrides only the endpoints it asserts
  on; ``page.route`` resolves **last-registered-first-matched**, so the
  catch-all goes first and specific overrides go last.
* **Sync over async:** the harness uses Playwright's *sync* API so
  individual tests stay readable; the uvicorn server runs in a
  separate thread.

### Common patterns

* Activate a top-level tab + sub-section by JS rather than chasing
  click coordinates — the sidebar layout has been refactored more
  than once and selector-based clicks keep re-breaking:

  ```python
  page.evaluate("() => activateTab('context-gateway')")
  page.evaluate("() => switchSettingsSection('ctx-skills')")
  ```

  Then wait on the actual mounted DOM via
  ``page.wait_for_function`` rather than ``wait_for_selector``; the
  populated-text check is more robust than visibility when multiple
  sections live in the DOM at once.

* For request-payload assertions, anchor on
  ``page.expect_request(lambda req: ..., timeout=4_000)`` rather than
  Python-side post-hoc lists. ``expect_request`` is the documented
  synchronization point; the route stub's Python-side capture list is
  a defence-in-depth check on slow CI runners.

* SSE / streamed responses: ``page.route`` with ``route.fulfill(body=)``
  works for one-shot replies. For chunked streams, see
  ``test_memory_dirs_chunk_progress.py`` for the ``add_init_script``
  + langchange-flag pattern that blocks on i18n init before firing
  ``setLang('ko')``.

### What goes here vs. in a Python-only test

* **Python unit / route tests** (``tests/test_web_routes_*.py``):
  endpoint contracts, JSON shapes, status codes, mtime guards.
* **Browser tests** (``tests/web/``): anything the *user-visible DOM*
  depends on — event handler wiring, i18n re-render on
  ``langchange``, ``data-i18n`` application, deep-link carriers, SSE
  consumers writing into the DOM, button-disable gates.

A bug that only surfaces when JS runs (the i18n init-order race in
PR #587, the ``data-i18n`` nested-children clobber in PR #595, the
duplicate ``event:matcher`` rule registry in PR #968) belongs in
``tests/web/``.

## Deferred ADRs

When you author or merge an ADR with `Status: Proposed (deferred pending
trigger)`, append a row to [`docs/adr/TRACKER.md`](docs/adr/TRACKER.md)
in the same PR. The tracker is the single place a maintainer scans to
see which open questions are due for review.

If you hit confusion or a use case that matches a deferred ADR's open
question, comment on the tracking issue with a quote + context, or
apply the `adr-feedback` label to your PR / issue. Signals collected
during a deferral window are what trigger (or close) the follow-up
decision ADR.

## Maintainer response expectations

memtomem is maintained by a small team. We aim for the following
**best-effort** windows on contributions — these are targets, not legal
commitments:

| Event | Target |
|-------|--------|
| First response on a new issue or PR | within 5 business days |
| Decision on a PR (merge / changes-requested / close) | within 14 business days of the first response |
| Security report (see [`SECURITY.md`](SECURITY.md)) | acknowledgement within 2 business days |

If a PR sits without contributor activity for 30 days the [stale
bot](.github/workflows/stale.yml) marks it `stale`; another 30 days of
silence closes it. A single comment or push clears the label — closure is
never a judgement on the change, just queue hygiene. Re-opening is always
welcome.

Labels that affect triage:

- `do-not-stale`, `pinned`, `release`, `security`, `needs-maintainer-decision`
  — exempt from the stale sweep.
- `needs-cla` — the CLA workflow has not yet recorded a signature; merge is
  blocked until the workflow re-checks (see CLA section below).
- `good first issue` — scoped to ≤3 files and no public API changes; check
  the comments for an existing claim before starting work. Web UI JavaScript
  changes don't get this label: each one also needs a cache-key bump (two
  more files, see [Static asset cache keys](#static-asset-cache-keys)) and,
  for interaction or i18n changes, a browser test.
- `help wanted` — larger than a first issue, or needs a setup most
  contributors don't have (for example a screen reader); a good next step
  after a first pull request.

If your PR is time-sensitive (security, regression on `main`, release
blocker) call it out in the description so we route it ahead of the queue.

## MCP Tool Error Response Contract

All MCP tool handlers use `@tool_handler` (`server/error_handler.py`) which
catches exceptions and returns one of four string prefixes:

| Prefix | When |
|--------|------|
| `Error: {msg}` | Known exceptions (`ValueError`, `StorageError`, etc.) or manual validation returns |
| `Error (retryable): {msg}` | `RetryableError` — transient failure, safe to retry |
| `Error (permanent): {msg}` | `PermanentError` — will not resolve with retries |
| `Error: internal error ({ExcType}: {msg})` | Unexpected exceptions |

**Key design decisions:**

- **Errors are always string returns, never raised exceptions.** The decorator
  catches all `Exception` subclasses and converts them to `"Error: …"` strings.
  This means the MCP protocol-level `isError` flag is never set by LTM tools.
  The STM proxy detects errors via `result.isError` (protocol level), not by
  parsing the `"Error: "` prefix — currently there is no programmatic consumer
  of the prefix in the STM proxy.
- **All new tools must use `@tool_handler`.** Without it, unhandled exceptions
  produce MCP protocol errors instead of user-friendly messages.
- **`str(exc)` is the message surface.** `FileNotFoundError` and
  `PermissionError` include full file paths in their default `str()`.
  See "Deployment assumptions" below.

**Deployment assumptions:** The error contract assumes a **local-only
server** (stdio or localhost). `str(exc)` for `FileNotFoundError` and
`PermissionError` exposes full filesystem paths in tool responses. If the
server is deployed over a network (SSE/HTTP), these messages must be
sanitised before reaching external clients — either by wrapping the
exceptions in the decorator or by adding a response filter. Changing the
deployment model without addressing this turns error messages into an
information disclosure surface.

## CLI output convention

When a CLI command needs machine-readable output, pick the option shape by
the command's output semantics, not by parity with any particular existing
command:

| When | Use |
|------|-----|
| The only meaningful alternative to default human-readable output is JSON (binary "human vs machine" scenario) | `--json` flag |
| There are genuine non-JSON output modes beyond cosmetic variants — e.g. `plain`, `context`, `smart`, `diff` | `--format [table\|json\|...]` |

Examples in the current CLI:

- `--json` — `mm watchdog status`, `mm watchdog run` (JSON is their only
  alternative output); `mm config show` and `mm status` (aliases of
  `--format json`).
- `--format` — `mm search` (has `context`, `smart`), `mm recall` (has
  `plain`), `mm config show` and `mm status` (all four keep the original
  option alongside `--json`, which is shorthand for `--format json`).
- `--json` write acks — `mm reset`, `mm purge`, `mm add` emit the
  write-command `{"ok": ...}` shape below.

**If the two-mode nature of a new command is uncertain** — i.e. it's
plausible a `context` / `digest` / `diff` mode gets added later — choose
`--format` from the start. Migrating from `--json` flag to `--format` is a
breaking change for scripts; going the other way isn't necessary.

### JSON error shape

Pick the `--json` error shape by whether the command's success payload
already disambiguates from an error:

| Command kind | Success shape                       | Error shape                              |
|--------------|-------------------------------------|------------------------------------------|
| **Read** (`list`, `get`, `show`, `events`, `status`) | `{"<items>": [...], "count": N}` — the keys self-disambiguate | `{"error": "<reason>"}` |
| **Write** (`log`, `add`, `set`, `run`) | `{"ok": true, ...}` — explicit flag | `{"ok": false, "reason": "<reason>"}` |

Both shapes remain machine-readable under failure, but the process exits
**1** for handled failures. Consumers should parse the JSON body for detail
and use the exit code for automation control flow. Successful operations and
valid no-op results exit 0; an explicit user interrupt exits 130. Unhandled
exceptions (programmer errors, not expected failure modes) also surface
nonzero through Click.

The success payload decides the shape, not the verb: a command that writes
but acknowledges without an `ok` flag (`mm session start`, `mm watchdog run`,
`mm index --flush`) answers failures with `{"error": ...}`. Route a
command's failures through `exit_json_failure(e, shape="error" | "ok")` in
`cli/_errors.py`, the `--json` twin of `raise_cli_error`. It puts a Click
error or a handled failure in the envelope. A handled failure is any
memtomem error, or a SQLite `OperationalError` whose result code blames the
environment: a locked, read-only or unreachable database, or a full disk.
Anything else stays a plain error with nothing on stdout, and so does a
usage error (exit 2): Click raises most of those while parsing options,
before the command runs.

Rationale: read success payloads (`events: [...]`, `sessions: [...]`)
are naturally disambiguated from `{error: ...}` by presence-of-key, so
an explicit `ok` flag is redundant noise. Write acks have no such
natural disambiguator — `{"event_id": ...}` vs `{"error": ...}` forces
consumers to check by key rather than by a single boolean. An explicit
`ok` flag is clearer for writes.

The text-path behavior is unchanged by `--json`. No-op / no-session
cases that are silent under text (hook callers depend on silence)
should emit the JSON error shape only when `--json` is set, so adding
the flag never breaks an existing text-path caller. Such a skip is a valid
no-op and exits 0 even under `--json`, while the same command's real failures
exit 1: `mm activity log --json` exits 0 for `no_active_session` and 1 for
`invalid_meta` and `write_failed`.

## Contributor License Agreement (CLA)

Before we can merge your first pull request, you need to sign the
[Contributor License Agreement](CLA.md). The CLA workflow will
automatically comment on your PR with instructions — you sign by replying
with:

> I have read the CLA Document and I hereby sign the CLA

The workflow records your signature and updates its comment, and the
`CLA / PR #<number>` status on your PR turns green once every contributor has signed.
A `Signed-off-by:` trailer on your commits (`git commit -s`) is not this
signature: it does not sign the CLA or satisfy the `CLA / PR #<number>` status.

You only need to sign once per GitHub account per repository. Because
memtomem and [memtomem-stm](https://github.com/memtomem/memtomem-stm) are
separate repositories with independent signature stores, contributors who
open pull requests against both projects need to sign in each repository
(still one-time per account). Your signature is stored in
`signatures/v1/cla.json` in whichever repository you signed.

The CLA is adapted from the Apache Software Foundation Individual
Contributor License Agreement with one additional section covering future
licensing rights. This preserves DAPADA Inc.'s ability to adopt different
license terms for the Work in the future (for example, a dual-licensing
arrangement) without needing to re-collect consent from every contributor.
The CLA does not change the current license of the Work, which remains
Apache License 2.0.

For questions about the CLA, contact contact@dapada.co.kr.

### AI-assisted contributions

You may use AI tools, such as code assistants or agents, to help write a
contribution. Using a tool does not change what you represent when you sign:
[Section 5 of the CLA](CLA.md#5-representations) still applies to each of
your own contributions. Before you submit tool-assisted work, review all of
it, make sure you can explain it, and take responsibility for it as if you
had written it by hand. Work that is not your original creation, for example
code or text a tool reproduced from someone else's work, is not part of your
own contribution: leave it out, or follow
[Section 7 of the CLA](CLA.md#7-submissions-on-behalf-of-others).

Please say in the pull request description which tools you used and for
what. This is not a gate. It tells the reviewer where to look harder.

## Reporting Issues

Open an issue at https://github.com/memtomem/memtomem/issues with:
- Steps to reproduce
- Expected vs actual behavior
- Environment (OS, Python version, memtomem version)
