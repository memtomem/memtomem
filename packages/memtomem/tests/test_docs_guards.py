"""Source-scan guards for public-doc cross-file invariants.

These guards protect invariants that code cannot enforce directly:

- Every editor integration's Verify Connection section must surface the
  `mm status` CLI — it's the terminal mirror of `mem_status` for users
  whose editor has not reconnected yet.
- Every editor integration's First Indexing example must use the same
  multiline `Indexing complete:` block, so users comparing editors see
  the same expected output shape.
- `mem_config` / `mem_embedding_reset` / `mem_reset` live in the Config
  tool group in both ``reference.md`` and ``mcp-clients.md``; both files
  must mark them with the ``\\*`` + ``MEMTOMEM_TOOL_MODE=full`` footnote,
  or users reading one file won't know they are gated.
- The Claude guide must describe automation as a separate opt-in plugin and
  must not reintroduce shell interpolation of hook event fields.
- Public guides must not use `````jsonc`` fences for
  ``config.d`` examples — the fragment loader at
  ``packages/memtomem/src/memtomem/config.py:1157`` calls strict
  ``json.loads`` and a ``//`` comment drops the fragment with only a
  startup-log WARNING (see #854).
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import shlex
import subprocess
import tomllib
import types
import typing
from pathlib import Path
from urllib.parse import unquote

import click
import pydantic
import pytest

from memtomem.cli import cli as _CLI
from memtomem.cli.init_presets import PRESETS
from memtomem.config import Mem2MemConfig
from memtomem.server import _ALL_REGISTERED_TOOLS, _CORE_TOOLS, _STANDARD_PACKS
from memtomem.server.tool_registry import ACTIONS

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GUIDES = _REPO_ROOT / "docs" / "guides"
_INTEGRATIONS = _GUIDES / "integrations"
_README = _REPO_ROOT / "README.md"
_PYPI_README = _REPO_ROOT / "packages" / "memtomem" / "README.md"
_SERVER_JSON = _REPO_ROOT / "server.json"


def _load_release_preflight() -> types.ModuleType:
    """The release gate's own validator, loaded by path.

    ``tools/`` is not an importable package and the release workflow runs the
    script with ``--no-project``, so it cannot import from the test suite and
    the test suite cannot import it by name. Loading it here is what keeps one
    definition of a well-formed registry record instead of two — the same
    ``importlib`` pattern ``test_release_preflight.py`` already uses.
    """
    path = _REPO_ROOT / "tools" / "release_preflight.py"
    spec = importlib.util.spec_from_file_location("release_preflight", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PLUGIN_README = _REPO_ROOT / "packages" / "memtomem-claude-plugin" / "README.md"
_CODEX_PLUGIN_README = _REPO_ROOT / "plugins" / "memtomem" / "README.md"
_NOTEBOOKS_README = _REPO_ROOT / "examples" / "notebooks" / "README.md"
_CONFIGURATION_GUIDE = _GUIDES / "configuration.md"
_LLM_PROVIDERS = _GUIDES / "llm-providers.md"
_CONTEXT_GATEWAY = _GUIDES / "context-gateway.md"
_UNINSTALL_GUIDE = _GUIDES / "uninstall.md"
_PLUGIN_CONTRACT = _REPO_ROOT / "packages" / "memtomem-plugin-assets" / "contract.toml"
_VIBE_GUIDE = _GUIDES / "vibe-coding-getting-started-ko.md"
_PLUGIN_QUICKSTART = _GUIDES / "plugin-quickstart.md"
_SRC = _REPO_ROOT / "packages" / "memtomem" / "src" / "memtomem"
_AUTOMATION_HOOKS_JSON = (
    _REPO_ROOT / "packages" / "memtomem-claude-automation-plugin" / "hooks" / "hooks.json"
)

_ASTERISK_TOOLS = ("mem_config", "mem_embedding_reset", "mem_reset")
_FOOTNOTE_PREFIX = r"\* Exposed as an individual tool only under `MEMTOMEM_TOOL_MODE=full`"


def _public_markdown() -> list[Path]:
    """Tracked public docs whose links and command examples are contractual."""
    roots = [
        _README,
        _REPO_ROOT / "README.ko.md",
        _PYPI_README,
        _PLUGIN_README,
        _NOTEBOOKS_README,
        _REPO_ROOT / "SECURITY.md",
        _REPO_ROOT / "CONTRIBUTING.md",
        _REPO_ROOT / "CLA.md",
    ]
    return sorted([*roots, *_GUIDES.rglob("*.md")])


# Tracked Markdown that is *not* documentation a reader ever follows:
# retrieval-eval corpora, vendored third-party docs, and the LLM prompt
# templates shipped under src/. Their links are fixture data, not promises.
# Exact paths, not globs: `:!*/prompts/*` would also silence a future
# reader-facing docs/**/prompts/ directory, and the exclusion is meant to
# cover exactly the shipped source templates.
_NON_DOC_MARKDOWN = (
    ":!packages/memtomem/tests/fixtures",
    ":!packages/memtomem/src/memtomem/web/static/vendor",
    ":!packages/memtomem/tests/web/vendor",
    ":!packages/memtomem/src/memtomem/summarization/prompts",
)


def _tracked_files(*pathspecs: str, root: Path = _REPO_ROOT) -> list[Path] | None:
    """Tracked files matching *pathspecs*, or None when *root* is not a repository.

    ``core.quotePath=false`` plus NUL separation keeps non-ASCII filenames
    usable: the default output would octal-escape and quote them, and the
    resulting path would then fail ``_read``'s existence assert with a
    misleading "Doc file missing" message.
    """
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotePath=false", "ls-files", "-z", "--", *pathspecs],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:  # pragma: no cover - git is present in CI
        pytest.skip("git is unavailable; cannot enumerate tracked files")
    except subprocess.CalledProcessError:  # pragma: no cover - CI is a checkout
        # git exists but there is no repository metadata (source archive,
        # exported tree).
        return None
    return sorted(root / path for path in result.stdout.split("\0") if path)


def _tracked_markdown() -> list[Path]:
    """Tracked Markdown documentation — guides, ADRs, plugin and package docs.

    Broader than :func:`_public_markdown` (which is the *contractual* surface)
    so a link rotting in an ADR or a plugin SKILL.md is caught too, but the
    non-documentation Markdown in ``_NON_DOC_MARKDOWN`` is excluded. Without
    repository metadata it falls back to the contractual surface, which is
    enumerated from the filesystem and needs no git.
    """
    tracked = _tracked_files("*.md", *_NON_DOC_MARKDOWN)
    return _public_markdown() if tracked is None else tracked


def _tracked_example_python(root: Path = _REPO_ROOT) -> list[Path]:
    """Tracked ``examples/**/*.py``, at any depth including ``examples/`` itself.

    Tracked only: an example run from a local ``.venv`` under ``examples/``
    would otherwise put site-packages into the scan. For the same reason there
    is no filesystem fallback — without repository metadata this is empty.
    """
    return _tracked_files(":(glob)examples/**/*.py", root=root) or []


def _read(path: Path) -> str:
    assert path.exists(), f"Doc file missing: {path}"
    return path.read_text(encoding="utf-8")


def _unwrapped(text: str) -> str:
    """Collapse all whitespace runs so prose pins survive re-wrapping."""
    return re.sub(r"\s+", " ", text)


def _plain(cell: str) -> str:
    """Strip Markdown emphasis/code markers so a cell can be compared exactly.

    ``**Never**`` and ``Never`` are the same claim to a reader, but an
    equality pin has to see one string. Comparing the stripped cell for
    *equality* is what stops a hedged rewrite (``Never for skills; Yes for
    agents``) from satisfying a guard that promises an unconditional value.

    Underscores are left alone on purpose: in these tables they carry
    identifiers such as ``chunk_progress`` far more often than emphasis.
    """
    return re.sub(r"[*`]", "", cell).strip()


def _table_row(text: str, key: str) -> list[str]:
    """Return the cells of the one Markdown table row keyed by *key*.

    Pins that need a *value* (a fan-out column, a default) must read the
    table, not the prose around it: prose can stay correct while the row
    it describes regresses.

    The key is matched against the first cell stripped of Markdown markup,
    for equality, and exactly one row must match. Substring-and-first-hit
    selection would let a ``…_LEGACY`` row shadow the real one — the guard
    would then assert the right value against the wrong row.
    """
    matches = [
        cells
        for line in text.splitlines()
        if line.startswith("|")
        for cells in [[cell.strip() for cell in line.strip().strip("|").split("|")]]
        if cells and _plain(cells[0]) == key
    ]
    assert matches, f"No table row keyed {key!r}"
    assert len(matches) == 1, f"{len(matches)} table rows keyed {key!r}; expected exactly one"
    return matches[0]


def _plugin_contract() -> dict:
    with _PLUGIN_CONTRACT.open("rb") as handle:
        return tomllib.load(handle)


@pytest.fixture(scope="module")
def claude_code() -> str:
    return _read(_INTEGRATIONS / "claude-code.md")


@pytest.fixture(scope="module")
def claude_desktop() -> str:
    return _read(_INTEGRATIONS / "claude-desktop.md")


@pytest.fixture(scope="module")
def cursor() -> str:
    return _read(_INTEGRATIONS / "cursor.md")


@pytest.fixture(scope="module")
def mcp_clients() -> str:
    return _read(_GUIDES / "mcp-clients.md")


@pytest.fixture(scope="module")
def reference() -> str:
    return _read(_GUIDES / "reference.md")


@pytest.fixture(scope="module")
def operations() -> str:
    return _read(_GUIDES / "reference" / "operations.md")


@pytest.fixture(scope="module")
def canonical_footnote(reference: str) -> str:
    """The tool-mode footnote line, extracted from reference.md.

    reference.md is the canonical source; other docs (mcp-clients.md)
    must carry this line verbatim. Extracting it here keeps parity
    failures scoped to "target file drifted" — if reference.md itself
    loses the footnote, this fixture fails and parity tests never run,
    so a reference-side regression can't be mistaken for a target-side one.
    """
    for line in reference.splitlines():
        if line.startswith(_FOOTNOTE_PREFIX):
            return line
    pytest.fail(
        f"reference.md lost its tool-mode footnote line (no line starts with {_FOOTNOTE_PREFIX!r})"
    )


class TestFreshnessCorrections:
    """Guard high-impact setup and safety claims against known regressions.

    Prose pins here go through ``_unwrapped`` so a paragraph re-wrap can't
    fail a claim that is still true; the negative pins stay literal because
    they name the exact wording that regressed.
    """

    def test_openai_cloud_example_sets_the_cloud_base_url(self) -> None:
        guide = _read(_LLM_PROVIDERS)
        assert "### OpenAI (cloud)" in guide, "llm-providers.md lost its OpenAI heading"
        assert "### Anthropic (cloud)" in guide, "llm-providers.md lost its Anthropic heading"
        section = guide.split("### OpenAI (cloud)", 1)[1].split("### Anthropic (cloud)", 1)[0]
        # The provider default is Ollama's localhost URL (config.py LLMConfig),
        # so the cloud example is wrong without an explicit base URL. No
        # ``/v1`` suffix: OpenAILLM posts to ``/v1/chat/completions``.
        assert "MEMTOMEM_LLM__BASE_URL=https://api.openai.com" in section

    def test_uninstall_force_keeps_positive_liveness_fail_closed(self) -> None:
        guide = _read(_UNINSTALL_GUIDE)
        # The inline comment on the ``--force`` example is what a skimming
        # reader acts on, so pin that line — not just the paragraph below it.
        # ``--force`` bypasses stale-pid/db-lock heuristics only; see the
        # option help in cli/uninstall_cmd.py and cli/reset_cmd.py.
        force_example = next(
            (line for line in guide.splitlines() if line.startswith("mm uninstall --force")),
            None,
        )
        assert force_example is not None, "uninstall.md lost its `mm uninstall --force` example"
        assert "stale-pid/db-lock heuristics only" in force_example, force_example
        assert "bypass the running-server safety check" not in guide
        assert "does **not** override a live instance-registry entry" in _unwrapped(guide)
        assert 'rm -rf "${XDG_RUNTIME_DIR:-${TMPDIR:-/tmp}}/memtomem"*' not in guide

    def test_project_local_is_never_described_as_pushed(self) -> None:
        guide = _read(_CONTEXT_GATEWAY)
        # The tier table is the value a reader looks up; the prose only
        # explains it. Pin the row, or the row can flip while the sentence
        # underneath stays true-looking.
        # Equality, not containment: a hedged cell ("Never for skills; Yes
        # for agents") must not satisfy a pin that promises an absolute.
        for tier, expected in (
            ("Project (local) (project_local)", "Never"),
            ("User (user)", "Yes"),
            ("Project (shared) (project_shared)", "Yes"),
        ):
            pushed = _plain(_table_row(guide, tier)[2])
            assert pushed == expected, f"{tier} fan-out cell is {pushed!r}, expected {expected!r}"
        assert "every tier Pushes" not in _unwrapped(guide)
        # Qualified on purpose: three (kind, runtime, tier) combinations are
        # NO_FANOUT in context/_runtime_targets.py even for the pushed tiers.
        assert (
            "tiers Push to the tools wherever that runtime supports the artifact kind"
            in _unwrapped(guide)
        )

    def test_embedding_and_summary_row_semantics_stay_corrected(self) -> None:
        """The two config rows this guide previously described backwards."""
        guide = _read(_CONFIGURATION_GUIDE)
        # indexing/engine.py gates on ``len(texts) > threshold`` per file, with
        # 0 meaning "always emit" — not "show a progress indicator per batch".
        progress = _plain(_table_row(guide, "MEMTOMEM_EMBEDDING__PROGRESS_THRESHOLD")[-1])
        assert progress == (
            "Emit per-file chunk_progress updates when one file produces more than "
            "this many chunks (0 = always emit)"
        ), progress
        # summarizer.py `_build_body` truncates (``joined[:max_chars]``); it
        # does not skip the summary for oversized sources.
        summary = _plain(_table_row(guide, "MEMTOMEM_INDEXING__SUMMARY_MAX_INPUT_CHARS")[-1])
        assert summary == (
            "Clamp the leading source body to this many characters before generating "
            "the per-source summary"
        ), summary

    def test_notebook_setup_covers_the_fourth_notebook(self) -> None:
        readme = _read(_NOTEBOOKS_README)
        # Pin the install command itself: the dependency names also appear in
        # surrounding prose, so a bare substring check stays green even after
        # the command a reader copies is deleted.
        assert "uv pip install langchain langgraph nest-asyncio" in _unwrapped(readme)
        assert "MEMTOMEM_FASTEMBED_CACHE" in readme


class TestLockSidecarDocs:
    """Pin the lock-sidecar section to the primitive and config it describes.

    Three guards are derived from behaviour: the sidecar name and placement
    come from the same ``memory_lock_path`` the indexer keys on, the two
    extension lists from a real ``discover_indexable_files`` run, and the
    "never indexed" claim from the live ``supported_extensions`` default. The
    other three pin prose the code cannot express — the ignore glob a reader
    copies, the never-delete-while-running rule, and the warning that naming a
    single file locks it before the chunker check. Those three guard the
    wording, not the behaviour behind it. (#2387)
    """

    @staticmethod
    def _section() -> str:
        guide = _read(_CONFIGURATION_GUIDE)
        heading = "### Lock sidecars"
        assert heading in guide, "configuration.md lost its lock-sidecar section"
        return guide.split(heading, 1)[1].split("\n### ", 1)[0]

    def test_guide_shows_the_real_sidecar_name_and_placement(self, tmp_path: Path) -> None:
        # ``memory_lock_path``, not ``_lock_path_for``: the indexer keys on the
        # former (indexing/engine.py ``_locked_index``), and only the former
        # resolves. Pinning the raw builder would stay green if the memory
        # domain moved its locks elsewhere, which is exactly the change that
        # would invalidate the guide's "beside the resolved file" claim.
        from memtomem.context._atomic import memory_lock_path

        source = tmp_path / "dir" / "notes.md"
        source.parent.mkdir(parents=True)
        source.write_text("# notes\n", encoding="utf-8")
        built = memory_lock_path(source)
        # An alias in a *different* directory is what makes the resolution
        # claim testable: without it, dropping ``.resolve()`` from
        # ``memory_lock_path`` leaves every other assertion here green while
        # the guide's "beside the resolved file" sentence becomes false.
        alias_dir = tmp_path / "alias"
        alias_dir.mkdir()
        alias = alias_dir / "link.md"
        try:
            alias.symlink_to(source)
        except (OSError, NotImplementedError):  # pragma: no cover - Windows w/o privilege
            pytest.skip("symlink creation is unavailable on this platform")
        assert memory_lock_path(alias) == built, (
            "an alias must take the target's sidecar, not one beside the link"
        )
        section = _unwrapped(self._section())
        # The whole sentence, not the bare name: the name also appears in the
        # ignore-glob paragraph below, so a substring check stays green even
        # after the sentence that *teaches* the rule has been broken.
        assert f"`{source.name}` is locked through `{built.name}` beside it" in section, (
            f"the guide must teach the mapping the code builds ({source.name} -> {built.name})"
        )
        # Adjacency is a claim about placement, so assert placement, not just
        # the filename: a central lock directory would keep the name and break
        # the sentence.
        assert built.parent == source.resolve().parent, (
            f"sidecar is no longer beside its source: {built}"
        )
        assert "beside the **resolved** file" in _unwrapped(section)

    def test_guide_publishes_the_ignore_glob_with_its_leading_dot(self) -> None:
        section = self._section()
        # The whole safety of the recipe is the leading dot: ``*.lock`` would
        # also match a tracked ``uv.lock``. Pin the line a reader copies, and
        # pin it as a full line so a weakened glob cannot satisfy it.
        assert "\n.*.lock\n" in section, "the guide lost its `.*.lock` ignore line"
        assert "\n*.lock\n" not in section, "the guide publishes a glob that matches uv.lock"

    def test_guide_states_the_never_delete_while_running_rule(self) -> None:
        # ``_atomic.py`` forbids unlinking a live sidecar; the guide is the
        # only place a user is told so. Positive full-phrase comparison.
        assert (
            "Do not mass-delete sidecars while an MCP server, `mm web`, "
            "or any `mm` command may be running"
        ) in _unwrapped(self._section())

    @staticmethod
    def _discovered_extensions(tmp_path: Path, **overrides: object) -> set[str]:
        """Extensions a real directory scan selects, measured not reasoned.

        The guide's list is the overlap of ``supported_extensions`` with the
        registered chunkers. That overlap used to differ from the config set,
        because an engine built without a registry registered the code
        chunkers only under a hard chunk budget (#2622). Driving
        ``discover_indexable_files`` over a tree with one file per configured
        extension is what makes this pin measure the promise a reader acts on
        rather than restate a constant.
        """
        from memtomem.indexing.engine import IndexEngine

        config = Mem2MemConfig().indexing
        for key, value in overrides.items():
            setattr(config, key, value)
        tree = tmp_path / "tree"
        tree.mkdir(parents=True)
        for ext in Mem2MemConfig().indexing.supported_extensions:
            (tree / f"sample{ext}").write_text("x\n", encoding="utf-8")
        # ``__init__`` only stores storage/embedder; discovery touches neither.
        engine = IndexEngine(storage=None, embedder=None, config=config)  # type: ignore[arg-type]
        found = engine.discover_indexable_files(tree, True, path_scope="explicit")
        return {path.suffix for path in found}

    def test_guide_lists_the_extensions_a_default_scan_really_selects(self, tmp_path: Path) -> None:
        default = self._discovered_extensions(tmp_path / "a")
        budgeted = self._discovered_extensions(tmp_path / "b", hard_max_chunk_tokens=256)
        section = _unwrapped(self._section())
        # Exact sets: a default scan selects every configured extension, code
        # included, and a hard chunk budget no longer changes which (#2622).
        expected = {
            ".md",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".py",
            ".pyi",
            ".js",
            ".jsx",
            ".mjs",
            ".cjs",
            ".ts",
            ".tsx",
            ".mts",
            ".cts",
            ".go",
            ".rs",
            ".java",
            ".c",
            ".h",
            ".cpp",
            ".hpp",
            ".cs",
            ".kt",
            ".swift",
            ".rb",
            ".sh",
        }
        assert default == expected, default
        assert budgeted == default, budgeted ^ default
        # Sentence boundaries, not bare lists: without the trailing punctuation
        # an appended extension keeps the substring.
        assert (
            "With the default settings that overlap is the whole default list, "
            "`.md`, `.json`, `.yaml`, `.yml`, `.toml`, "
            "`.py`, `.pyi`, `.js`, `.jsx`, `.mjs`, `.cjs`, "
            "`.ts`, `.tsx`, `.mts`, `.cts`, "
            "`.go`, `.rs`, `.java`, `.c`, `.h`, `.cpp`, `.hpp`, "
            "`.cs`, `.kt`, `.swift`, `.rb` and `.sh`, "
            "so an indexed code repository picks up sidecars next to its source files too."
            in section
        ), "the guide's default-overlap list no longer matches discovery"
        assert "The code chunkers are always registered:" in section, (
            "the guide no longer says the code chunkers need no configuration"
        )
        assert "hard_max_chunk_tokens" not in section, (
            "the guide ties sidecar placement to a hard chunk budget again"
        )

    def test_guide_warns_that_a_named_file_locks_before_the_chunker_check(self) -> None:
        # `mm index mod.txt` leaves `.mod.txt.lock` even though no chunker
        # handles `.txt`, because the L2 acquire in ``_locked_index`` runs above
        # the registry check in ``_index_file``. Pinned by behaviour in
        # test_memory_crud_cross_process.py.
        assert (
            "Naming a single file directly (`mm index <file>`) locks it before that check"
            in _unwrapped(self._section())
        )

    def test_sidecars_are_really_outside_the_indexed_extensions(self) -> None:
        # The guide promises sidecars are never indexed themselves. That is
        # true only while ``.lock`` stays out of the default extension set.
        assert ".lock" not in Mem2MemConfig().indexing.supported_extensions
        assert "`.lock` is not a supported extension" in _unwrapped(self._section())


class TestIntegrationsMmStatus:
    def test_claude_code_surfaces_mm_status(self, claude_code: str) -> None:
        assert "mm status" in claude_code

    def test_claude_desktop_surfaces_mm_status(self, claude_desktop: str) -> None:
        assert "mm status" in claude_desktop

    def test_cursor_surfaces_mm_status(self, cursor: str) -> None:
        assert "mm status" in cursor


class TestIntegrationsIndexingBlock:
    def test_claude_code_indexing_block(self, claude_code: str) -> None:
        assert "Indexing complete:" in claude_code

    def test_claude_desktop_indexing_block(self, claude_desktop: str) -> None:
        assert "Indexing complete:" in claude_desktop

    def test_cursor_indexing_block(self, cursor: str) -> None:
        assert "Indexing complete:" in cursor, (
            "cursor.md First Indexing example must use the multiline "
            "'Indexing complete:' block (Files scanned / Total chunks / "
            "Indexed / Skipped / Deleted) — parity with claude-code.md "
            "and claude-desktop.md."
        )


class TestToolModeFootnoteParity:
    def test_reference_marks_tools(self, reference: str) -> None:
        for name in _ASTERISK_TOOLS:
            assert f"`{name}`\\*" in reference, (
                f"reference.md Config table must tag `{name}` with `\\*`."
            )

    def test_mcp_clients_marks_tools(self, mcp_clients: str) -> None:
        for name in _ASTERISK_TOOLS:
            assert f"`{name}`\\*" in mcp_clients, (
                f"mcp-clients.md Config table must tag `{name}` with `\\*` "
                f"(parity with reference.md so users see the tool-mode gate)."
            )

    def test_mcp_clients_matches_reference_footnote(
        self, canonical_footnote: str, mcp_clients: str
    ) -> None:
        assert canonical_footnote in mcp_clients, (
            "mcp-clients.md must carry reference.md's tool-mode footnote "
            "line verbatim so the CLI / Web UI alternate-access hint stays "
            "in sync across the two Config-table entry points."
        )

    def test_no_public_doc_gates_the_capability_on_full_mode(self) -> None:
        """No public doc may pair an asterisk tool with ``full`` mode without
        saying the action still runs through ``mem_do``.

        The two Config tables were not the only place claiming these features
        need ``full`` — ``reference/data-config-cli.md`` and
        ``configuration.md`` said it too. Scoping the guard to the tables would
        have left the misconception in print, so scan every public markdown
        file instead of enumerating the known ones.

        Matching is per **paragraph**, not per line. A line-scoped version of
        this check inspected zero lines in this repo: the claim wraps across
        lines in both prose passages, and the two Config-table footnotes carry
        no tool name at all (the asterisk does that job). It would only have
        caught the exact single-line phrasing it replaced — the sweep scoped by
        one enumeration and then guarded by the same enumeration.

        Note for whoever edits the footnotes: ``canonical_footnote`` extracts a
        single *line*, so the reference.md / mcp-clients.md footnotes must stay
        on one line for the parity test above.
        """
        offenders: list[str] = []
        for path in _public_markdown():
            text = path.read_text(encoding="utf-8")
            for block in re.split(r"\n\s*\n", text):
                flat = " ".join(block.split())
                if "MEMTOMEM_TOOL_MODE=full" not in flat:
                    continue
                if not any(name in flat for name in _ASTERISK_TOOLS):
                    continue
                if "mem_do(" in flat:
                    continue
                lineno = text[: text.index(block)].count("\n") + 1
                offenders.append(f"{path.relative_to(_REPO_ROOT)}:{lineno}")
        assert not offenders, (
            "these lines gate mem_config / mem_embedding_reset / mem_reset on "
            f"MEMTOMEM_TOOL_MODE=full without noting the mem_do route: {offenders}. "
            "Only the individual tool name requires full mode; the actions are "
            "@register-ed and reachable in core/standard via mem_do."
        )

    def test_footnote_states_mem_do_remains_available(self, canonical_footnote: str) -> None:
        """The asterisk gates the individual *tool name*, not the capability.

        All three tools are ``@register``-ed, so ``mem_do(action="config")``
        works in core and standard mode — an earlier footnote read as if the
        feature itself required ``full`` and pointed users at the CLI as the
        only alternative.
        """
        assert "mem_do(" in canonical_footnote, (
            "the tool-mode footnote must say the actions stay reachable through "
            "mem_do in core/standard mode, not just that full mode is required"
        )
        for name in _ASTERISK_TOOLS:
            action = name.removeprefix("mem_")
            assert f'"{action}"' in canonical_footnote, (
                f"footnote must name the mem_do action '{action}' for {name}"
            )


class TestWebRemoteAccessDocs:
    """#1618: the ``mm web`` remote-access flags are security-critical
    (they gate off-loopback exposure and startup refuses without them),
    so the operations guide must document them — and the doc must track
    the live CLI, not a remembered spelling. ``TestDocumentedCliExists``
    strips flags when validating ``mm ...`` snippets, so this guard
    checks the flag surface explicitly."""

    _REMOTE_FLAGS = ("--allow-remote-ui", "--trusted-origin", "--trusted-host")

    def test_flags_exist_on_live_cli(self) -> None:
        web = _CLI.commands["web"]
        live = {p for param in web.params for p in param.opts}
        for flag in self._REMOTE_FLAGS:
            assert flag in live, (
                f"{flag} disappeared from `mm web` — update the Remote access "
                "section in docs/guides/reference/operations.md in the same PR."
            )

    def test_operations_documents_every_remote_flag(self, operations: str) -> None:
        assert "### Remote access" in operations
        for flag in self._REMOTE_FLAGS:
            assert flag in operations, (
                f"operations.md Remote access section lost {flag} — it must "
                "name every off-loopback opt-in flag (#1618)."
            )

    def test_operations_names_the_refusal_and_proxy_guidance(self, operations: str) -> None:
        # The two security-load-bearing statements: startup refuses
        # off-loopback binds, and public exposure needs an authenticating
        # reverse proxy (no first-party auth, ADR-0029).
        assert "refuses to start" in operations
        assert "reverse proxy" in operations
        assert "0029-mcp-network-transport-auth-stance.md" in operations


class TestOptionalClaudeAutomationDocs:
    def test_guide_names_the_separate_automation_plugin(self, claude_code: str) -> None:
        assert "/plugin install memtomem-automation@memtomem" in claude_code
        assert "separate opt-in" in claude_code or "second plugin" in claude_code

    def test_guide_does_not_publish_broken_shell_interpolation(self, claude_code: str) -> None:
        assert "${prompt}" not in claude_code
        assert "${tool_input" not in claude_code
        assert "mm session end --auto" not in claude_code

    def test_automation_hooks_use_dispatcher_and_second_timeouts(self) -> None:
        hooks = json.loads(_AUTOMATION_HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]
        assert set(hooks) == {"SessionStart", "UserPromptSubmit", "PostToolUse", "Stop"}
        for event, rules in hooks.items():
            for rule in rules:
                for handler in rule["hooks"]:
                    assert handler["command"] == "uv"
                    # The whole list: the dispatcher takes exactly one argument, so anything
                    # between the script and the event makes it exit without doing anything.
                    assert handler["args"] == [
                        "run",
                        "--no-project",
                        "python",
                        "${CLAUDE_PLUGIN_ROOT}/bin/hook_dispatch.py",
                        event,
                    ]
                    assert 0 < handler["timeout"] <= 120


class TestPluginManualCoexistenceCallout:
    """The Claude guide must describe BOTH plugin/manual coexistence cases.

    Claude Code suppresses the plugin-bundled MCP server only when a manual
    ``claude mcp add`` entry launches the *same command and arguments*
    (measured on 2.1.218: env vars are not compared; suppression logs
    ``Suppressing plugin MCP server ... duplicates manually-configured``).
    The manual registrations our own guides teach (bare ``memtomem-server``,
    ``uvx --python 3.12 --isolated --from "memtomem[all]==<ver>"``) use a *different*
    command, so plugin-on-top-of-manual runs two servers against one store.
    An unconditional "nothing runs twice" promise was wrong for exactly the
    users who followed our docs — keep both cases and the migration
    commands in the callout, and keep the false promise from coming back.
    """

    def test_callout_names_both_namespaces_and_the_remediation(self, claude_code: str) -> None:
        assert "mcp__plugin_memtomem_memtomem__mem_" in claude_code
        assert "mcp__memtomem__mem_" in claude_code
        assert "claude mcp remove memtomem" in claude_code
        assert "/plugin uninstall memtomem@memtomem" in claude_code

    def test_callout_documents_the_duplicate_case(self, claude_code: str) -> None:
        assert "duplicate registrations are possible" in claude_code
        assert "do not prove two live processes" in claude_code
        assert "same command" in claude_code.lower()

    def test_released_diagnostic_is_offered_both_with_and_without_mm_on_path(self) -> None:
        """``--claude-mcp`` ships now, but the plugin still does not install ``mm``.

        Through 0.5.x the option existed only in a source checkout, so every
        one of these surfaces told the reader to run it through
        ``uv run --project <checkout>``. 0.6.0 published it, which retires that
        advice — but only half of the original caveat expired. Installing the
        plugin registers an MCP server, not the CLI, so a plugin-only user
        still has no ``mm`` on PATH and still needs the second form.

        So this pins both arms and the reason for the second one, and keeps
        the source-checkout command from coming back: it now points at a
        workaround for a limitation the release removed, which is worse than
        no advice because it reads as current.
        """
        plugin_guidance = [
            _REPO_ROOT / path
            for workflow in ("setup", "status")
            for path in (
                f"packages/memtomem-plugin-assets/workflows/{workflow}.claude.md",
                f"packages/memtomem-claude-plugin/skills/{workflow}/SKILL.md",
            )
        ]
        with (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").open("rb") as handle:
            version = tomllib.load(handle)["project"]["version"]
        for path in (
            _PLUGIN_README,
            _VIBE_GUIDE,
            _PLUGIN_QUICKSTART,
            _INTEGRATIONS / "claude-code.md",
            *plugin_guidance,
        ):
            text = _read(path)
            fenced = [line.strip() for line, in_fence in _iter_code_context(text) if in_fence]
            # The copy-pasteable command is the pinned one, and only that one:
            # a bare ``mm`` block would fail on the machine these surfaces are
            # written for, which is what
            # ``test_plugin_readme_fresh_env_blocks_have_no_bare_mm`` holds.
            # Compared whole rather than by substring, because the pinned line
            # itself ends in "mm doctor --claude-mcp".
            assert (
                f'uvx --python 3.12 --from "memtomem[all]=={version}" mm doctor --claude-mcp'
                in fenced
            )
            assert "mm doctor --claude-mcp" not in fenced
            # The shorthand still has to be mentioned, in prose, for readers
            # who do have the CLI.
            assert "`mm doctor --claude-mcp`" in text
            assert "PATH" in text
            assert "/mcp" in text
            assert "uv run --project" not in text
            for line, in_fence in _iter_code_context(text):
                if in_fence and "doctor --claude-mcp" in line:
                    assert "--directory" not in line

    def test_no_doc_promises_unconditional_suppression(self) -> None:
        offenders = [
            str(path.relative_to(_REPO_ROOT))
            for path in (*_GUIDES.rglob("*.md"), _PLUGIN_README, _README, _PYPI_README)
            if "nothing runs twice" in path.read_text(encoding="utf-8").lower()
        ]
        assert not offenders, (
            "Unconditional suppression promise reappeared (only true for same-signature "
            f"manual entries; see claude-code.md coexistence callout): {offenders}"
        )

    def test_mcp_clients_links_the_coexistence_check(self, mcp_clients: str) -> None:
        # Collapse prose wrapping so the phrase pins don't depend on line breaks.
        flat = " ".join(mcp_clients.split())
        assert "differ from the plugin's pinned launch command" in flat
        assert "can run **two** servers against the same store" in flat
        assert "`/mcp` shows which are connected" in flat
        assert "integrations/claude-code.md" in flat

    def test_displayed_plugin_launch_is_the_one_the_plugin_ships(self) -> None:
        # Both guides show the plugin's launch so a reader can compare a manual entry
        # with it; a command the plugin no longer runs makes that comparison wrong.
        manifest = json.loads(_read(_REPO_ROOT / "packages/memtomem-claude-plugin/.mcp.json"))
        server = manifest["mcpServers"]["memtomem"]
        words = [f"'{arg}'" if "[" in arg else arg for arg in server["args"]]
        launch = f"`{server['command']} {' '.join(words)}`"
        for path in (_GUIDES / "mcp-clients.md", _INTEGRATIONS / "claude-code.md"):
            flat = " ".join(_read(path).split())
            assert launch in flat, f"{path.name} does not show the shipped launch {launch}"

    def test_preinstall_diagnostic_is_a_prediction_to_repeat_after_installing(self) -> None:
        # Before installation the check knows only the launch its own release bundles;
        # the marketplace plugin can be newer (#3488), so every surface that offers the
        # check says to run it again once the plugin is installed.
        workflows = _REPO_ROOT / "packages" / "memtomem-plugin-assets" / "workflows"
        for path, phrase in (
            (_PLUGIN_QUICKSTART, "Run the diagnostic again after installing"),
            (_VIBE_GUIDE, "설치 후에 진단을 한 번 더 실행하세요"),
            (_PLUGIN_README, "repeat the check after installing"),
            (_INTEGRATIONS / "claude-code.md", "repeat the diagnostic after installing"),
            (workflows / "setup.claude.md", "repeat the diagnostic after installation"),
            (workflows / "status.claude.md", "repeat the diagnostic after installation"),
        ):
            flat = " ".join(_read(path).split())
            assert phrase in flat, f"{path.relative_to(_REPO_ROOT)} lost the post-install repeat"


class TestNoJsoncFenceInPublicGuides:
    """Public guides must not use ```` ```jsonc ```` fences.

    The fragment loader at
    ``packages/memtomem/src/memtomem/config.py:1157`` calls
    ``json.loads`` strictly; ``//`` comments and trailing commas raise
    ``JSONDecodeError`` which the surrounding ``except`` swallows with
    only a startup-log WARNING (lines 1158-1160). A user who copy-pastes
    a ``jsonc`` block from a guide ends up with a fragment that never
    loads and an "exclude_patterns aren't applied" symptom that's hard
    to trace back to that warn line. The canonical post-fix shape is
    the pure-JSON fence + prose lead-in + per-row table established by
    PR #853 in ``multi-device-sync.md`` and applied to
    ``configuration.md`` in #854.
    """

    def test_no_jsonc_fence_in_any_public_guide(self) -> None:
        offenders = sorted(
            str(md.relative_to(_REPO_ROOT))
            for md in _GUIDES.rglob("*.md")
            if "```jsonc" in md.read_text(encoding="utf-8")
        )
        assert not offenders, (
            "Public guides use ```jsonc fences which the strict "
            "json.loads fragment loader cannot parse "
            "(packages/memtomem/src/memtomem/config.py:1157). Use "
            "```json + pure JSON inside the fence and move any //-style "
            "annotations to surrounding prose or a per-row table — see "
            "PR #853 / multi-device-sync.md:262-268 for the canonical "
            f"shape, and #854 for the trap. Offenders: {offenders}"
        )


# ===========================================================================
# Doc <-> source drift guards.
#
# These three guards catch the class of documentation bug fixed in
# #1453-#1459 the moment it is reintroduced: a CLI command/flag that no
# longer exists (e.g. the nonexistent ``mm server``), a ``MEMTOMEM_*`` env
# var that is a typo or was removed, and an internal link/anchor that no
# longer resolves. The source of truth is introspected live (the Click tree,
# the pydantic settings model, the on-disk headings), so the guards update
# themselves -- there is no hand-maintained list to drift.
#
# Direction is doc -> source (every *documented* item must exist). The
# reverse direction (every command/var must be documented) is a separate,
# noisier completeness concern and is intentionally not enforced here.
# ===========================================================================


def _iter_code_context(text: str):
    """Yield ``(line, in_fence)`` so callers can scope to code, not prose.

    A prose mention such as an inline-code ``mm`` followed by ordinary words
    must not be validated as an invocation; only fenced blocks and inline-code
    spans that actually contain ``mm <word>`` are.
    """
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        yield line, in_fence


def _doc_mm_paths(text: str) -> set[tuple[str, ...]]:
    """Leading bare-word token sequence of every ``mm ...`` call in code.

    Collects every leading token that looks like a command/subcommand name
    (``[a-z][a-z0-9-]*``) and stops at the first argument, flag, or
    placeholder (``<name>`` / ``--apply`` / ``~/notes`` / ``key.path``), so
    what remains is the candidate command path to walk against the Click
    tree -- at full depth, not just two levels.
    """
    paths: set[tuple[str, ...]] = set()
    for line, in_fence in _iter_code_context(text):
        if not in_fence and "no top-level" in line.lower():
            continue
        segments: list[str] = []
        if in_fence:
            segments = re.findall(r"(?<![\w-])(?:uv run )?mm ([a-z][^\n`#]*)", line)
        else:
            for span in re.findall(r"`([^`]+)`", line):
                if span.startswith(("mm ", "uv run mm ")):
                    segments.append(re.sub(r"^(?:uv run )?mm ", "", span))
        for seg in segments:
            toks: list[str] = []
            for word in seg.split():
                if re.fullmatch(r"[a-z][a-z0-9-]*", word):
                    toks.append(word)
                else:
                    break
            if toks:
                paths.add(tuple(toks))
    return paths


_CLI_DOCS = tuple(_public_markdown())


class TestDocumentedCliExists:
    """Every ``mm <cmd ...>`` shown in the docs must resolve in ``memtomem.cli``."""

    def test_documented_mm_commands_resolve(self) -> None:
        offenders: list[str] = []
        for doc in _CLI_DOCS:
            for path in _doc_mm_paths(_read(doc)):
                node: click.Command = _CLI
                walked: list[str] = []
                for tok in path:
                    if not isinstance(node, click.Group):
                        break  # reached a leaf command; remaining tokens are args
                    if tok not in node.commands:
                        where = (
                            "a command" if not walked else f"a subcommand of `{' '.join(walked)}`"
                        )
                        offenders.append(
                            f"{doc.name}: `mm {' '.join([*walked, tok])}` -- `{tok}` is not {where}"
                        )
                        break
                    node = node.commands[tok]
                    walked.append(tok)
        assert not offenders, (
            "Docs reference CLI commands/subcommands that no longer exist in "
            "memtomem.cli (fix the doc or the command):\n  " + "\n  ".join(sorted(set(offenders)))
        )

    def test_current_release_changelog_mm_commands_resolve(self) -> None:
        """Every ``mm …`` path in the CURRENT release's CHANGELOG section exists.

        v0.3.12 shipped an entry for ``mm context import --overwrite`` — a
        command that never existed (the flag lives on ``init``) — and it
        survived review because nothing walks changelog command mentions
        against the live Click tree (#1922). Scope: the topmost versioned
        section only (historical sections legitimately describe commands that
        have since been renamed or removed), command paths only (flags in
        prose are often illustrative fragments like ``--summary/--auto``).
        """
        changelog = _read(_REPO_ROOT / "CHANGELOG.md")
        sections = re.split(r"^## \[", changelog, flags=re.MULTILINE)
        current = next(
            (s for s in sections[1:] if not s.startswith("Unreleased")),
            None,
        )
        assert current is not None, "CHANGELOG has no versioned section"
        # ``Unreleased`` is walked too: skipping it let a bad command name sit in
        # the notes until release day, which is exactly when nobody re-reads
        # them. Entries land here first, so this is where the guard pays off.
        unreleased = next((s for s in sections[1:] if s.startswith("Unreleased")), "")
        offenders: list[str] = []
        for path in _doc_mm_paths(current + "\n" + unreleased):
            node: click.Command = _CLI
            walked: list[str] = []
            for tok in path:
                if not isinstance(node, click.Group):
                    break  # leaf reached; remaining tokens are arguments
                if tok not in node.commands:
                    offenders.append(f"`mm {' '.join([*walked, tok])}`")
                    break
                node = node.commands[tok]
                walked.append(tok)
        assert not offenders, (
            "The current release's CHANGELOG section references CLI commands "
            "that do not exist (fix the entry before shipping the notes):\n  "
            + "\n  ".join(sorted(set(offenders)))
        )

    def test_documented_mm_flags_resolve(self) -> None:
        """Flags shown on one-line or backslash-continued calls exist live."""
        offenders: list[str] = []
        for doc in _CLI_DOCS:
            text = _read(doc).replace("\\\n", " ")
            for line, in_fence in _iter_code_context(text):
                segments: list[str] = []
                if in_fence:
                    segments = re.findall(r"(?<![\w-])(?:uv run )?mm ([^\n`#;|&]+)", line)
                else:
                    if "future" in line.lower():
                        continue
                    for span in re.findall(r"`([^`]+)`", line):
                        segments.extend(re.findall(r"(?<![\w-])(?:uv run )?mm ([^;|&]+)", span))
                for segment in segments:
                    try:
                        tokens = shlex.split(segment)
                    except ValueError:
                        continue
                    node: click.Command = _CLI
                    walked: list[str] = []
                    for token in tokens:
                        if token.startswith("-"):
                            opt = token.split("=", 1)[0]
                            if opt in {"--", "--help", "-h"}:
                                continue
                            live = {o for param in node.params for o in param.opts}
                            if opt not in live:
                                command = " ".join(["mm", *walked])
                                offenders.append(f"{doc.name}: `{command} {opt}`")
                            continue
                        if isinstance(node, click.Group) and token in node.commands:
                            node = node.commands[token]
                            walked.append(token)
        assert not offenders, (
            "Docs reference flags that do not exist on the resolved live CLI command:\n  "
            + "\n  ".join(sorted(set(offenders)))
        )


def _settings_class(annotation: object) -> type[pydantic.BaseModel] | None:
    """The nested settings model an annotation points at, unwrapping
    ``Annotated[...]`` and ``Optional`` / ``X | None`` wrappers; else ``None``.
    """
    ann = annotation
    if hasattr(ann, "__metadata__"):  # Annotated[T, ...]
        ann = typing.get_args(ann)[0]
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        non_none = [a for a in typing.get_args(ann) if a is not type(None)]
        ann = non_none[0] if len(non_none) == 1 else None
    if isinstance(ann, type) and issubclass(ann, pydantic.BaseModel):
        return ann
    return None


def _pydantic_env_vars(model: type[pydantic.BaseModel], prefix: str = "MEMTOMEM_") -> set[str]:
    """All ``MEMTOMEM_*`` names derivable from a pydantic settings model."""
    out: set[str] = set()
    for name, field in model.model_fields.items():
        sub = _settings_class(field.annotation)
        if sub is not None:
            out |= _pydantic_env_vars(sub, f"{prefix}{name.upper()}__")
        else:
            out.add(f"{prefix}{name.upper()}")
    return out


def _pydantic_section_env_vars(
    model: type[pydantic.BaseModel], prefix: str = "MEMTOMEM_"
) -> set[str]:
    """The bare ``MEMTOMEM_<SECTION>`` names, which bind a section as JSON.

    pydantic-settings accepts a whole nested model as one JSON-valued variable
    alongside the exploded ``__`` spelling, and memtomem honours both against
    ``config.json`` (issue #2390) — so the guide is allowed to name them.
    Derived from the model for the same reason the leaf names are: a new
    section is covered the day it lands.
    """
    out: set[str] = set()
    for name, field in model.model_fields.items():
        sub = _settings_class(field.annotation)
        if sub is not None:
            out.add(f"{prefix}{name.upper()}")
            out |= _pydantic_section_env_vars(sub, f"{prefix}{name.upper()}__")
    return out


# ``MEMTOMEM_*`` vars read straight from ``os.environ`` rather than declared as
# pydantic settings fields. A new env-only knob that gets documented must be
# added here; ``test_env_only_allowlist_is_real`` asserts every entry is an
# actual literal in the source so this list cannot itself drift into fiction.
_ENV_ONLY_VARS = frozenset(
    {
        "MEMTOMEM_TOOL_MODE",  # server/__init__.py
        "MEMTOMEM_EXTRA_TOOLS",  # server/__init__.py (#2918)
        "MEMTOMEM_WEB__MODE",  # web/app.py (_WEB_MODE_ENV)
        "MEMTOMEM_WEB__HOST",  # web/app.py
        "MEMTOMEM_WEB__PORT",  # web/app.py
        "MEMTOMEM_WEB__CSRF_ENFORCE",  # web/app.py (_CSRF_ENFORCE_ENV) + middleware/csrf.py
        "MEMTOMEM_LOG_LEVEL",  # server/lifespan.py
        "MEMTOMEM_LOG_FORMAT",  # server/lifespan.py
        "MEMTOMEM_WIKI_PATH",  # wiki/store.py
        "MEMTOMEM_FASTEMBED_CACHE",  # embedding/fastembed_cache.py
        "MEMTOMEM_INDEX_DEBOUNCE_QUEUE",  # indexing/debounce.py
    }
)


def _source_env_literals() -> set[str]:
    """Every ``MEMTOMEM_*`` literal present anywhere in src (used only to
    sanity-check that the env-only allowlist names are real)."""
    blob = "\n".join(p.read_text(encoding="utf-8") for p in _SRC.rglob("*.py"))
    return set(re.findall(r"MEMTOMEM_[A-Z0-9_]+", blob))


class TestDocumentedEnvVarsExist:
    """Every ``MEMTOMEM_*`` in configuration.md must exist in source."""

    def test_env_only_allowlist_is_real(self) -> None:
        bogus = _ENV_ONLY_VARS - _source_env_literals()
        assert not bogus, f"_ENV_ONLY_VARS names not found as literals in src: {sorted(bogus)}"

    def test_configuration_env_vars_resolve(self) -> None:
        valid = (
            _pydantic_env_vars(Mem2MemConfig)
            | _pydantic_section_env_vars(Mem2MemConfig)
            | _ENV_ONLY_VARS
        )
        used = set(re.findall(r"MEMTOMEM_[A-Z0-9_]+", _read(_GUIDES / "configuration.md")))
        unknown = used - valid
        assert not unknown, (
            "configuration.md documents MEMTOMEM_* variables that are neither a "
            "pydantic settings field nor a known os.environ read "
            f"(typo, removed, or missing from _ENV_ONLY_VARS?): {sorted(unknown)}"
        )

    def test_every_settings_leaf_is_documented(self) -> None:
        expected = _pydantic_env_vars(Mem2MemConfig)
        used = set(re.findall(r"MEMTOMEM_[A-Z0-9_]+", _read(_GUIDES / "configuration.md")))
        missing = expected - used
        assert not missing, (
            "configuration.md must name every pydantic settings leaf, including "
            "deprecated compatibility fields (mark them deprecated rather than "
            f"silently omitting them): {sorted(missing)}"
        )


def _slug(text: str) -> str:
    """GitHub-style heading anchor slug (no collapse of repeated separators)."""
    s = text.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    return s.replace(" ", "-")


def _anchors(md_text: str) -> set[str]:
    """Heading slugs (with -1/-2 dedup) plus explicit HTML ``<a id|name>``."""
    out: set[str] = set()
    seen: dict[str, int] = {}
    for line in md_text.splitlines():
        m = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
        if not m:
            continue
        base = _slug(m.group(1))
        n = seen.get(base, 0)
        out.add(base if n == 0 else f"{base}-{n}")
        seen[base] = n + 1
    for aid in re.findall(r"<a[^>]+(?:id|name)=\"([^\"]+)\"", md_text):
        out.add(aid.lower())
    return out


_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
_REFERENCE_LINK_TARGET = re.compile(r"^\s*\[(?!\^)[^\]]+\]:\s*(\S+)")
_GITHUB_BLOB_PREFIX = "https://github.com/memtomem/memtomem/blob/main/"
_GITHUB_TREE_PREFIX = "https://github.com/memtomem/memtomem/tree/main/"


def _same_repo_absolute_target(raw: str) -> str | None:
    for prefix in (_GITHUB_BLOB_PREFIX, _GITHUB_TREE_PREFIX):
        if raw.startswith(prefix):
            return raw.removeprefix(prefix)
    return None


class TestInternalDocLinksResolve:
    """Internal links and anchors across every tracked Markdown file resolve."""

    def test_links_and_anchors_resolve(self) -> None:
        docs = _tracked_markdown()
        anchor_cache: dict[Path, set[str]] = {}
        offenders: list[str] = []
        for doc in docs:
            text = _read(doc)
            for line, in_fence in _iter_code_context(text):
                if in_fence:
                    continue
                # Drop inline-code spans so a `[title](target)` shown as a
                # literal example (reference.md:692) is not read as a link.
                line = re.sub(r"`[^`]*`", "", line)
                targets = list(_LINK.findall(line))
                reference_target = _REFERENCE_LINK_TARGET.match(line)
                if reference_target:
                    targets.append(reference_target.group(1))
                for raw in targets:
                    target = raw.strip().strip("<>")
                    same_repo = _same_repo_absolute_target(target)
                    if same_repo is not None:
                        target = same_repo
                    elif target.startswith(("http://", "https://", "mailto:", "tel:")):
                        continue
                    file_part, _, anchor = target.partition("#")
                    if file_part:
                        tgt = (
                            (_REPO_ROOT / unquote(file_part)).resolve()
                            if same_repo is not None
                            else (doc.parent / unquote(file_part)).resolve()
                        )
                        try:
                            tgt.relative_to(_REPO_ROOT)
                        except ValueError:
                            offenders.append(f"{doc.name}: target escapes repository -> {target}")
                            continue
                        if not tgt.exists():
                            offenders.append(f"{doc.name}: missing target -> {target}")
                            continue
                        anchor_src = tgt
                    else:
                        anchor_src = doc
                    if anchor and anchor_src.suffix == ".md":
                        if anchor_src not in anchor_cache:
                            anchor_cache[anchor_src] = _anchors(_read(anchor_src))
                        if anchor.lower() not in anchor_cache[anchor_src]:
                            offenders.append(f"{doc.name}: broken anchor -> {target}")
        assert not offenders, "Broken internal doc links/anchors:\n  " + "\n  ".join(offenders)

    def test_no_duplicate_generated_heading_slugs(self) -> None:
        offenders: list[str] = []
        for doc in _public_markdown():
            text = _read(doc)
            seen: set[str] = set()
            for line, in_fence in _iter_code_context(text):
                if in_fence:
                    continue
                match = re.match(r"^#{1,6}\s+(.*?)\s*#*\s*$", line)
                if not match:
                    continue
                slug = _slug(match.group(1))
                if slug in seen:
                    offenders.append(f"{doc.relative_to(_REPO_ROOT)}: {slug}")
                seen.add(slug)
        assert not offenders, (
            "Duplicate public heading slugs make generated anchors ambiguous:\n  "
            + "\n  ".join(offenders)
        )

    def test_restructured_entrypoints_keep_compatibility_anchors(self) -> None:
        required = {
            _README: {"3-use", "4-web-ui-optional"},
            _GUIDES / "README.md": {
                "set-up",
                "tune",
                "power-features",
                "reference--lifecycle",
            },
            _GUIDES / "getting-started.md": {
                "pick-an-embedding-path-optional",
                "choose-your-setup",
                "claude-code",
                "cursor-windsurf-claude-desktop-antigravity-cli-gemini-cli",
                "verify-connection",
                "1-index-your-notes",
                "2-search",
                "3-add-a-memory",
                "4-recall-recent-memories",
            },
            _GUIDES / "mcp-clients.md": {
                "available-mcp-tools-96",
                "verify-connection",
                "verify-connection-1",
                "verify-connection-2",
            },
        }
        for doc, expected in required.items():
            missing = expected - _anchors(_read(doc))
            assert not missing, f"{doc.name} lost compatibility anchors: {sorted(missing)}"


def _quick_start(text: str) -> str:
    match = re.search(r"^## Quick Start\s*$\n(.*?)(?=^##\s)", text, re.MULTILINE | re.DOTALL)
    assert match is not None, "README lost its `## Quick Start` section"
    return match.group(1)


def _fenced_blocks(text: str, language: str) -> list[str]:
    return re.findall(rf"```{language}\n(.*?)\n```", text, re.DOTALL)


class TestPublicReadmeAndExamples:
    _QUICK_START_COMMANDS = (
        "mm init",
        "mm status",
        'mm add "Deployment checklist uses blue-green rollout" --tags ops',
        'mm search "blue-green"',
    )

    @pytest.mark.parametrize("readme", [_README, _PYPI_README])
    def test_readmes_share_quick_start_contract(self, readme: Path) -> None:
        section = _quick_start(_read(readme))
        positions = [section.find(command) for command in self._QUICK_START_COMMANDS]
        assert all(position >= 0 for position in positions), (
            f"{readme.name} must contain the shared deterministic Quick Start: "
            f"{self._QUICK_START_COMMANDS}"
        )
        assert positions == sorted(positions), f"{readme.name} Quick Start command order drifted"

    @pytest.mark.parametrize("readme", [_README, _PYPI_README])
    def test_readmes_state_hook_and_stm_boundaries(self, readme: Path) -> None:
        text = _read(readme).lower()
        assert "hook-free by default" in text
        assert "memtomem-stm" in text
        assert "optional" in text

    def test_pypi_readme_uses_absolute_markdown_links(self) -> None:
        offenders = []
        for raw in _LINK.findall(_read(_PYPI_README)):
            target = raw.strip().strip("<>")
            file_part = target.partition("#")[0]
            if file_part.endswith(".md") and not target.startswith("https://"):
                offenders.append(target)
        assert not offenders, f"PyPI README has relative Markdown links: {offenders}"

    @staticmethod
    def _install_section(text: str) -> str:
        # Parsed, not matched: a `## ` shell comment inside a fence is not a heading.
        return _heading_section(text, "## Install")

    @staticmethod
    def _h2_headings(text: str) -> list[str]:
        """The text of each level-2 heading, as markdown-it parses them."""
        from markdown_it import MarkdownIt

        lines = text.splitlines()
        return [
            lines[token.map[0]].rstrip().removeprefix("## ")
            for token in MarkdownIt("commonmark").parse(text)
            if token.type == "heading_open" and token.tag == "h2" and token.map
        ]

    @staticmethod
    def _bash_lines(text: str, pattern: str) -> list[str]:
        """Every fenced Bash line matching ``pattern``, in order, duplicates kept."""
        wanted = re.compile(pattern)
        return [
            line.strip()
            for block in _fenced_blocks(text, "bash")
            for line in block.splitlines()
            if wanted.search(line.strip())
        ]

    _PLUGIN_INSTALL = (
        r"^(claude plugin (marketplace add|install)|codex plugin (marketplace add|add)) "
    )

    @pytest.mark.parametrize("readme", [_README, _PYPI_README])
    def test_install_section_plugin_commands_match_the_quickstart(self, readme: Path) -> None:
        # The quickstart installs Claude Code at project scope; the README's first screen
        # installs at the CLI's default scope and links there for one project only.
        readme_lines = self._bash_lines(self._install_section(_read(readme)), self._PLUGIN_INSTALL)
        guide = _read(_GUIDES / "plugin-quickstart.md")
        guide_lines: list[str] = []
        for line in self._bash_lines(guide, self._PLUGIN_INSTALL):
            line = line.replace(" --scope project", "")
            if line not in guide_lines:
                guide_lines.append(line)
        assert len(guide_lines) == 4, guide_lines
        assert readme_lines == guide_lines

    @pytest.mark.parametrize("readme", [_README, _PYPI_README])
    def test_install_section_leaves_store_setup_to_the_plugin_quickstart(
        self, readme: Path
    ) -> None:
        # Whether a reader already has a store (config.json, config.d fragments, env) is the
        # quickstart's call; the first screen links its store step instead of running init.
        section = self._install_section(_read(readme))
        # Any user-store init, in a fence of any language or inline, bare or through uvx;
        # `mm mem init` registers a tier instead.
        assert re.findall(r".*\bmm\s+init\b.*", section) == []
        guide = _read(_GUIDES / "plugin-quickstart.md")
        store_steps = [
            heading
            for heading in self._h2_headings(guide)
            if " mm init " in _heading_section(guide, f"## {heading}")
        ]
        assert len(store_steps) == 1, store_steps
        anchors = re.findall(r"plugin-quickstart\.md#([\w-]+)\)", section)
        assert _slug(store_steps[0]) in anchors, (store_steps, anchors)
        # When to run each host's coexistence check differs (Codex reports a duplicate only
        # once the plugin is installed), so the section links the guide's section for it,
        # ahead of both hosts' plugin commands, instead of naming the checks itself.
        assert "mm doctor" not in section
        coexistence = "## Keep manual MCP and plugin skills"
        assert coexistence in _read(_GUIDES / "mcp-clients.md").splitlines()
        link = f"mcp-clients.md#{_slug(coexistence.removeprefix('## '))})"
        assert section.count(link) == 1, link
        for host_command in ("claude plugin marketplace add", "codex plugin marketplace add"):
            assert section.index(link) < section.index(host_command), host_command
        # The brief stops until the project tier exists, so the fenced tier command comes
        # before each host's brief.
        bash = self._bash_lines(section, r".")
        assert bash.count("mm mem init --scope project_local") == 1, bash
        tier = section.index("```bash\nmm mem init --scope project_local\n```")
        for brief in ("`/memtomem:brief`", "`$memtomem:memtomem-brief`"):
            assert brief in section, brief
            assert tier < section.index(brief), brief

    def test_korean_readme_plugin_commands_match_the_english_readme(self) -> None:
        # The Korean README carries its own install commands instead of a link.
        korean = _read(_REPO_ROOT / "README.ko.md")
        for pattern in (self._PLUGIN_INSTALL, r"^uv tool install ", r"^mm mem init "):
            english = self._bash_lines(self._install_section(_read(_README)), pattern)
            assert english, pattern
            assert self._bash_lines(korean, pattern) == english, pattern

    @pytest.mark.parametrize(
        ("readme", "heading"),
        [
            (_README, "## Install"),
            (_PYPI_README, "## Install"),
            (_REPO_ROOT / "README.ko.md", "## 시작하기"),
        ],
    )
    def test_first_handoff_saves_before_it_resumes(self, readme: Path, heading: str) -> None:
        # A new project has no checkpoint, so a first step of `brief` or `resume` finds nothing.
        section = _heading_section(_read(readme), heading)
        for command in ("/memtomem:", "$memtomem:memtomem-"):
            steps = [
                f"`{command}{step}" for step in ("handoff save`", "handoff resume <", "brief`")
            ]
            assert all(step in section for step in steps), steps
            positions = [section.index(step) for step in steps]
            assert positions == sorted(positions), steps
        assert section.index("mm mem init --scope project_local") < section.index("handoff save`")

    def test_normal_mcp_examples_do_not_override_saved_memory_dirs(self) -> None:
        mcp_clients = _read(_GUIDES / "mcp-clients.md")
        ordinary, marker, overrides = mcp_clients.partition("## 11. Environment Variable Overrides")
        assert marker
        assert "MEMTOMEM_INDEXING__MEMORY_DIRS" not in ordinary
        assert "MEMTOMEM_INDEXING__MEMORY_DIRS" in overrides
        for name in ("claude-code.md", "cursor.md", "claude-desktop.md"):
            assert "MEMTOMEM_INDEXING__MEMORY_DIRS" not in _read(_INTEGRATIONS / name)

    def test_mcp_json_and_toml_examples_parse(self) -> None:
        docs = [_GUIDES / "mcp-clients.md", *_INTEGRATIONS.glob("*.md")]
        for doc in docs:
            for index, block in enumerate(_fenced_blocks(_read(doc), "json"), start=1):
                try:
                    json.loads(block)
                except json.JSONDecodeError as exc:
                    pytest.fail(f"{doc.name} JSON block {index} is not copy-paste valid: {exc}")
            for index, block in enumerate(_fenced_blocks(_read(doc), "toml"), start=1):
                try:
                    tomllib.loads(block)
                except tomllib.TOMLDecodeError as exc:
                    pytest.fail(f"{doc.name} TOML block {index} is not copy-paste valid: {exc}")

    def test_hidden_qa_commands_stay_out_of_public_docs(self) -> None:
        blob = "\n".join(_read(doc) for doc in _public_markdown())
        assert "mm context seed-validation" not in blob
        assert "mm agent debug-resolve" not in blob

    def test_add_file_help_matches_scope_aware_path_resolution(self) -> None:
        add = _CLI.commands["add"]
        file_param = next(param for param in add.params if param.name == "file_name")
        assert "selected scope's memory directory" in (file_param.help or "")
        assert "~/.memtomem/memories" not in (file_param.help or "")


def _vibe_section(guide: str, heading_keyword: str) -> str:
    """Body of the first ``##`` section whose heading contains ``heading_keyword``."""
    match = re.search(
        rf"^##[^\n]*{re.escape(heading_keyword)}[^\n]*$\n(.*?)(?=^## |\Z)",
        guide,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"vibe guide lost its '{heading_keyword}' section"
    return match.group(1)


def _markdown_link_targets(text: str) -> set[str]:
    """Markdown link destinations (anchor stripped) — prose/comment URLs don't count."""
    targets = set()
    for raw in _LINK.findall(text):
        targets.add(raw.strip().strip("<>").partition("#")[0])
    return targets


class _QuickstartLocale(typing.NamedTuple):
    """The localized strings one quickstart pins; the commands are shared."""

    path: Path
    preparation: str
    round_trip: str
    new_session: str
    memory: str
    codex_remember: str
    claude_search: str
    codex_search: str
    skill_count: str
    required: tuple[str, ...]


_QUICKSTARTS = (
    _QuickstartLocale(
        path=_PLUGIN_QUICKSTART,
        preparation="check the one tool you use",
        round_trip="Save your first memory",
        new_session="Find it again in a new session",
        memory=(
            "In every project, keep explanations short and quote code identifiers "
            "exactly as written."
        ),
        codex_remember="Use the $memtomem:memtomem-remember skill to save this personal preference: ",
        claude_search="/memtomem:search code identifiers exactly",
        codex_search=(
            'Use the $memtomem:memtomem-search skill to find "code identifiers exactly" and show the source.'
        ),
        skill_count="show {} skills, including `status`",
        required=("BM25-only", "cloud sync", "API key", "explicitly"),
    ),
    _QuickstartLocale(
        path=_VIBE_GUIDE,
        preparation="평소 쓰는 도구",
        round_trip="첫 기억을 저장",
        new_session="새 세션에서 다시 찾기",
        memory="모든 프로젝트에서 설명은 한국어로 받고, 코드 식별자는 원문 표기를 유지한다.",
        codex_remember="$memtomem:memtomem-remember 스킬로 다음 개인 선호를 저장해줘: ",
        claude_search="/memtomem:search 코드 식별자는 원문",
        codex_search='$memtomem:memtomem-search 스킬로 "코드 식별자는 원문"을 찾고 출처도 보여줘.',
        skill_count="`status`를 포함한 스킬 {}개",
        required=("BM25-only", "클라우드 동기화", "API key", "명시적"),
    ),
)
_QUICKSTART_IDS = [locale.path.name for locale in _QUICKSTARTS]


def _fenced_commands(text: str) -> list[str]:
    """Lines of the ``bash`` fences, trailing comments dropped — the copy-pasted part."""
    commands: list[str] = []
    for block in re.findall(r"^```bash\n(.*?)^```", text, re.MULTILINE | re.DOTALL):
        for line in block.splitlines():
            command = line.partition(" #")[0].strip()
            if command:
                commands.append(command)
    return commands


class TestPluginQuickstarts:
    """The English plugin quickstart and its Korean counterpart.

    The two are written separately, not generated, so the localized prose is
    pinned per guide and the shared parts are pinned as parity: a command added
    to one guide alone fails here rather than leaving the other a step behind.
    """

    def test_public_entrypoints_link_both_quickstarts(self) -> None:
        entrypoints = (
            _README,
            _PYPI_README,
            _GUIDES / "README.md",
            _GUIDES / "getting-started.md",
            _GUIDES / "reference.md",
            _INTEGRATIONS / "claude-code.md",
            _INTEGRATIONS / "codex.md",
            _PLUGIN_README,
            _CODEX_PLUGIN_README,
        )
        for locale in _QUICKSTARTS:
            relative = locale.path.name
            for entrypoint in entrypoints:
                targets = _markdown_link_targets(_read(entrypoint))
                assert any(
                    target.endswith(f"/{relative}") or target == relative for target in targets
                ), f"{entrypoint.relative_to(_REPO_ROOT)} must link {relative}"
            assert (
                f"https://github.com/memtomem/memtomem/blob/main/docs/guides/{relative}"
            ) in _markdown_link_targets(_read(_PYPI_README))

    def test_the_two_quickstarts_link_each_other(self) -> None:
        english, korean = (_read(locale.path) for locale in _QUICKSTARTS)
        assert _VIBE_GUIDE.name in _markdown_link_targets(english)
        assert _PLUGIN_QUICKSTART.name in _markdown_link_targets(korean)

    def test_the_two_quickstarts_run_the_same_commands(self) -> None:
        english, korean = (_fenced_commands(_read(locale.path)) for locale in _QUICKSTARTS)
        assert english, "the English quickstart lost its bash blocks"
        assert english == korean

    def test_the_two_quickstarts_invoke_the_same_workflows(self) -> None:
        """The slash commands and Codex skills live in ``text`` fences and prose.

        Those are localized around the workflow name, so the bash parity above
        does not see them; the sequence of workflow names is what both share.
        """
        workflow = re.compile(r"/memtomem:[a-z-]+|\$memtomem:memtomem-[a-z-]+")
        english, korean = (workflow.findall(_read(locale.path)) for locale in _QUICKSTARTS)
        assert english, "the English quickstart names no workflow"
        assert english == korean

    @pytest.mark.parametrize("locale", _QUICKSTARTS, ids=_QUICKSTART_IDS)
    def test_quickstart_states_the_shipped_skill_count(self, locale: _QuickstartLocale) -> None:
        skills = [path for path in (_PLUGIN_README.parent / "skills").iterdir() if path.is_dir()]
        assert locale.skill_count.format(len(skills)) in _read(locale.path)

    def test_the_two_quickstarts_keep_the_same_outline(self) -> None:
        english, korean = (
            re.findall(r"^(#{2,3}) ", _read(locale.path), re.MULTILINE) for locale in _QUICKSTARTS
        )
        assert english == korean

    @pytest.mark.parametrize("locale", _QUICKSTARTS, ids=_QUICKSTART_IDS)
    def test_plugin_install_commands_match_supported_public_flow(
        self, locale: _QuickstartLocale
    ) -> None:
        guide = _read(locale.path)
        commands = (
            "claude plugin marketplace add memtomem/memtomem",
            "claude plugin install memtomem@memtomem --scope project",
            "codex plugin marketplace add memtomem/memtomem",
            "codex plugin add memtomem@memtomem",
        )
        for command in commands:
            assert command in guide

    def test_fresh_store_bootstrap_is_shared_and_precedes_client_branches(self) -> None:
        version = _plugin_contract()["core"]["version"]
        bootstrap = (
            f"uvx --python 3.12 --from 'memtomem[onnx]=={version}' mm init "
            "--preset minimal --non-interactive --mcp skip"
        )
        status = f"uvx --python 3.12 --from 'memtomem[onnx]=={version}' mm status"
        project_store = f"uvx --python 3.12 --from 'memtomem[onnx]=={version}' mm mem init --scope project_local"

        guides = tuple(locale.path for locale in _QUICKSTARTS)
        for path in (*guides, _PLUGIN_README, _CODEX_PLUGIN_README):
            text = _read(path)
            name = path.relative_to(_REPO_ROOT)
            assert text.count(bootstrap) == 1, f"{name} must keep exactly one shared bootstrap"
            assert status in text, f"{name} lost the bootstrap status check"
            assert project_store in text, f"{name} lost the project store command"
            # uv resolves a requirement that names an extra against the first Python it
            # finds and stops when that one is older than 3.12 (#3488), so no command
            # in these four files runs uvx without the interpreter request.
            assert "uvx --from" not in text, f"{name} runs uvx without `--python 3.12`"
            # Every documented `mm init` (as opposed to `mm mem init`) must carry
            # `--mcp skip` — the plugin supplies the MCP server, so a bootstrap
            # variant without it would register a second server.
            for line in text.splitlines():
                if re.search(r"(?<!mem )\bmm init\b", line):
                    assert "--mcp skip" in line, (
                        f"{name} documents an `mm init` without `--mcp skip`: {line!r}"
                    )

        claude_flow = (
            bootstrap,
            status,
            "claude plugin marketplace add memtomem/memtomem",
            "claude plugin install memtomem@memtomem --scope project",
            "/memtomem:status",
            "/memtomem:remember",
            "/memtomem:search",
        )
        codex_flow = (
            bootstrap,
            status,
            "codex plugin marketplace add memtomem/memtomem",
            "codex plugin add memtomem@memtomem",
            "$memtomem:memtomem-status",
            "$memtomem:memtomem-remember",
            "$memtomem:memtomem-search",
        )
        for path in guides:
            guide = _read(path)
            for flow in (claude_flow, codex_flow):
                positions = [guide.index(step) for step in flow]
                assert positions == sorted(positions), (
                    f"{path.name} onboarding order drifted: {flow}"
                )

    @pytest.mark.parametrize("locale", _QUICKSTARTS, ids=_QUICKSTART_IDS)
    def test_mixed_beginner_path_links_official_client_install_docs(
        self, locale: _QuickstartLocale
    ) -> None:
        preparation = _vibe_section(_read(locale.path), locale.preparation)
        targets = _markdown_link_targets(preparation)
        assert "https://code.claude.com/docs/en/quickstart" in targets
        assert "https://learn.chatgpt.com/docs/codex/cli" in targets

    @pytest.mark.parametrize("locale", _QUICKSTARTS, ids=_QUICKSTART_IDS)
    def test_first_round_trip_uses_user_scope_and_exact_keyword_search(
        self, locale: _QuickstartLocale
    ) -> None:
        guide = _read(locale.path)
        round_trip = _vibe_section(guide, locale.round_trip)
        new_session = _vibe_section(guide, locale.new_session)

        # The first save targets the default user scope — no project-tier init
        # inside the round trip or the new-session verification.
        for section in (round_trip, new_session):
            assert "mm mem init" not in section
            assert "project_local" not in section

        assert f"/memtomem:remember {locale.memory}" in round_trip
        assert f"{locale.codex_remember}{locale.memory}" in round_trip
        assert round_trip.index("/memtomem:remember") < round_trip.index(locale.claude_search)
        assert round_trip.index("$memtomem:memtomem-remember") < round_trip.index(
            locale.codex_search
        )

        # The search keywords are a verbatim run of the stored sentence: BM25
        # matches words, so a paraphrase would make the first check fail.
        keywords = locale.claude_search.removeprefix("/memtomem:search ")
        assert keywords in locale.memory
        assert f'"{keywords}"' in locale.codex_search

        # The new-session check repeats the exact stored keywords for both clients.
        assert locale.claude_search in new_session
        assert locale.codex_search in new_session

        # Project-tier init is introduced only after the round trip succeeds.
        assert guide.index("mm mem init --scope project_local") > guide.index(locale.new_session)

    @pytest.mark.parametrize("locale", _QUICKSTARTS, ids=_QUICKSTART_IDS)
    def test_first_success_workflows_match_plugin_contract(self, locale: _QuickstartLocale) -> None:
        guide = _read(locale.path)
        workflows = {row["id"]: row for row in _plugin_contract()["workflows"]}
        for workflow_id in ("status", "remember", "search"):
            row = workflows[workflow_id]
            assert f"/memtomem:{workflow_id}" in guide
            assert f"$memtomem:{row['codex_name']}" in guide
        assert workflows["remember"]["effect"] == "write"
        assert workflows["remember"]["implicit"] is False
        assert workflows["status"]["effect"] == "read"
        assert workflows["search"]["effect"] == "read"

    @pytest.mark.parametrize("locale", _QUICKSTARTS, ids=_QUICKSTART_IDS)
    def test_public_quickstart_keeps_beginner_scope_and_safety_boundaries(
        self, locale: _QuickstartLocale
    ) -> None:
        guide = _read(locale.path)
        for required in locale.required:
            assert required in guide
        for advanced_or_private in (
            "docs/reports/",
            "project_shared",
            "mm ingest codex-memory",
            "memtomem-automation",
        ):
            assert advanced_or_private not in guide


# Mentions of a past core release that are history, not a pin a bump must move.
# (repo-relative path, fragment, reason): a match of the previous release is
# exempt only when it lies inside an occurrence of the fragment on the same
# line; ``None`` exempts the whole file. A spelling is never exempt by shape —
# a new historical reference is added here on purpose (#2888).
_PRIOR_RELEASE_MENTIONS: tuple[tuple[str, str | None, str], ...] = (
    ("CHANGELOG.md", None, "the release log"),
    ("examples/onboarding/VALIDATION.md", None, "dated validation record"),
    ("examples/onboarding/slateharbor/VALIDATION.md", None, "dated validation record"),
    ("examples/workflows/VALIDATION.md", None, "dated validation record"),
    (
        "docs/adr/0011-canonical-artifact-scope-hierarchy.md",
        None,
        "decision record dating the bare --yes deprecation window",
    ),
    (
        "docs/adr/0030-explicit-preview-pull.md",
        None,
        "decision record dating the bare --yes deprecation window",
    ),
    ("README.md", "a backup made before 0.7.0", "bundle v1-v3 predate the v4 format"),
    (
        "docs/guides/reference/data-config-cli.md",
        "a backup made before 0.7.0",
        "bundle v1-v3 predate the v4 format",
    ),
    (
        "docs/guides/reference/data-config-cli.md",
        "with 0.7.0 or later",
        "floor for restoring a v4 bundle",
    ),
    ("docs/guides/multi-device-sync.md", "memtomem 0.7.0 or later", "floor for a v4 bundle"),
    ("docs/guides/context-gateway.md", "since 0.7.0", "release that refused a bare --yes"),
    (
        "docs/guides/mcp-clients.md",
        "0.7.1 or later",
        "floor for the doctor --mcp-client options",
    ),
    (
        "docs/guides/reference/operations.md",
        "0.6.12 added PKCS#8",
        "release that added the redaction pattern",
    ),
    (
        "packages/memtomem-antigravity-plugin/README.md",
        "new in memtomem 0.7.0",
        "release the plugin first shipped in",
    ),
    (
        "docs/guides/integrations/codex.md",
        "memtomem 0.7.2 or later",
        "floor for mem_update_coverage",
    ),
    (
        "docs/guides/project-workflows.md",
        "memtomem `0.7.2` and later have the tool",
        "floor for mem_update_coverage",
    ),
    (
        "docs/guides/configuration.md",
        "entries created by `mm init` in memtomem 0.7.2 or earlier",
        "last release whose mm init wrote no MEMTOMEM_EXTRA_TOOLS (#2970)",
    ),
    (
        "docs/guides/integrations/kimi-code.md",
        "from 0.7.2 and earlier writes no `env`",
        "last release whose mm init wrote no MEMTOMEM_EXTRA_TOOLS (#2970)",
    ),
    (
        "docs/guides/integrations/kimi-code.md",
        "`0.7.3` and later (the entry below",
        "first release whose mm init writes MEMTOMEM_EXTRA_TOOLS (#2970)",
    ),
    (
        "packages/langchain-memtomem/README.md",
        "`memtomem>=0.7.9,<0.9`",
        "langchain-memtomem's floor: first release whose create_components takes its options",
    ),
    # The langchain package's own release log, on the same floor.
    *(
        ("packages/langchain-memtomem/CHANGELOG.md", fragment, reason)
        for fragment, reason in (
            ("`memtomem>=0.7.9,<0.8`", "the requirement 0.2.1 declared"),
            ("memtomem 0.7.9 adds; against", "first release with the create_components options"),
            (
                "would be. memtomem 0.7.9",
                "release that narrowed the BM25 path fallback (#3208)",
            ),
            (
                "memtomem 0.7.9, which adds the `create_components` keyword",
                "first release with bm25_path_fallback",
            ),
            ("Needs memtomem 0.7.9 as well", "first release with chunk_source_labels"),
        )
    ),
    (
        "packages/memtomem-hermes-memory/README.md",
        "memtomem 0.7.8 or newer",
        "floor for Hermes mirroring: first release with hermes_mirror_apply",
    ),
    (
        "packages/memtomem-hermes-plugin/README.md",
        "0.7.8 and earlier also offered them",
        "last release with the context write tools on MCP",
    ),
    # The harvest workflow's tool-absent stop, in its source and every rendered skill.
    *(
        (path, "memtomem 0.7.2 or later", "floor for mem_update_coverage")
        for path in (
            "packages/memtomem-plugin-assets/workflows/harvest.md",
            "packages/memtomem-claude-plugin/skills/harvest/SKILL.md",
            "plugins/memtomem/skills/memtomem-harvest/SKILL.md",
            "packages/memtomem-kimi-skills/skills/memtomem-harvest/SKILL.md",
            "packages/memtomem-antigravity-plugin/skills/memtomem-harvest/SKILL.md",
            "packages/memtomem-cursor-plugin/skills/memtomem-harvest/SKILL.md",
        )
    ),
    ("packages/langchain-memtomem/CHANGELOG.md", None, "the langchain-memtomem release log"),
    (
        "docs/guides/korean-keyword-search.md",
        "memtomem 0.7.17's",
        "release the quoted warnings were measured on",
    ),
    (
        "docs/guides/korean-keyword-search.md",
        "from 0.7.17, and the rebuild",
        "release that added tokenizer_switch_pending",
    ),
    (
        "docs/guides/korean-keyword-search.md",
        "memtomem 0.7.17 and BM25",
        "release the timing was measured on",
    ),
    (
        "packages/memtomem-hermes-memory/README.md",
        "newer than 0.7.17",
        "first release with the mirror size and exclusion fixes",
    ),
    (
        "packages/memtomem-hermes-memory/README.md",
        "0.7.8 through 0.7.17",
        "releases without the mirror size and exclusion fixes",
    ),
    # langchain-memtomem's runtime-lock protocol, first taken with core 0.7.18 (#4007).
    *(
        (path, fragment, "first release that takes the per-user runtime lock (#4007)")
        for path, fragment in (
            ("packages/langchain-memtomem/README.md", "With memtomem 0.7.18"),
            ("packages/langchain-memtomem/README.md", "0.7.18 or later on both sides"),
            ("packages/langchain-memtomem/docs/protocol.md", "exclude a memtomem 0.7.18"),
            ("packages/langchain-memtomem/docs/protocol.md", "with memtomem 0.7.18 or later"),
            ("packages/langchain-memtomem/docs/protocol.md", "(memtomem 0.7.18 or later)"),
        )
    ),
    # The keyword-index sections say what 0.8.0 was the last release to do.
    *(
        ("docs/guides/configuration.md", fragment, reason)
        for fragment, reason in (
            (
                "memtomem 0.8.0 and earlier do not update the record",
                "last release without the tokenizer record",
            ),
            (
                "later than 0.8.0: 0.8.0 gives the same reply",
                "last release whose rebuild adds no prefix index",
            ),
            (
                "than 0.8.0, its reply passes step 5",
                "last release whose rebuild adds no prefix index",
            ),
            (
                "memtomem 0.8.0 or earlier keep their old form",
                "last release that indexed Japanese and Chinese text unsplit",
            ),
        )
    ),
    (
        "docs/adr/0045-shared-daemon-and-stdio-bridge.md",
        "`memtomem[onnx]` 0.8.0 was resolved",
        "dated measurement in a decision record",
    ),
    (
        "tools/shared-daemon-memory/README.md",
        "plugin pin `memtomem[onnx]==0.8.0`",
        "release the measurement ran on",
    ),
    # fastembed's version, which happens to equal a memtomem release.
    ("tools/cpu-embedding/README.md", "FastEmbed 0.8.0", "fastembed's version"),
    ("tools/cpu-embedding/REPORT.ko.md", "FastEmbed 0.8.0", "fastembed's version"),
    (
        "tools/retrieval-eval/DIMENSION_SWEEP_REPORT.md",
        "| fastembed | 0.8.0 |",
        "fastembed's version",
    ),
    (
        "tools/retrieval-eval/MODEL_COMPARISON_REPORT.md",
        "| fastembed | 0.8.0 |",
        "fastembed's version",
    ),
)
_VERSION_IN_FRAGMENT = re.compile(r"\d+\.\d+\.\d+")


def _release_mention(version: str) -> re.Pattern[str]:
    # The boundaries keep 0.7.0 from matching inside 10.7.0, 0.7.01 or 0.7.0.1.
    return re.compile(rf"(?<![\d.]){re.escape(version)}(?!\d|\.\d)")


def _unexempt_mentions(line: str, mention: re.Pattern[str], fragments: list[str]) -> list[str]:
    """Matches of *mention* in *line* that no fragment occurrence contains.

    Spans are computed on the original line; deleting a fragment first could
    join its neighbours into a new match or split a real one.
    """
    spans = [
        (found.start(), found.end())
        for fragment in fragments
        for found in re.finditer(re.escape(fragment), line)
    ]
    return [
        match.group(0)
        for match in mention.finditer(line)
        if not any(start <= match.start() and match.end() <= end for start, end in spans)
    ]


def _doc_lines(path: Path, root: Path = _REPO_ROOT) -> list[tuple[str, str]]:
    """(location, line) pairs; a notebook contributes its cell sources, not outputs."""
    rel = path.relative_to(root).as_posix()
    if path.suffix != ".ipynb":
        return [(f"{rel}:{n}", line) for n, line in enumerate(_read(path).splitlines(), 1)]
    lines: list[tuple[str, str]] = []
    for index, cell in enumerate(json.loads(_read(path))["cells"]):
        source = cell["source"]
        text = source if isinstance(source, str) else "".join(source)
        lines.extend(
            (f"{rel}#cell{index}:{n}", line) for n, line in enumerate(text.splitlines(), 1)
        )
    return lines


def _expected_mem_do_category_table() -> str:
    """The reference's category table exactly as the registry dictates it."""
    by_category: dict[str, list[str]] = {}
    for name, info in sorted(ACTIONS.items()):
        mark = "" if f"mem_{name}" in _ALL_REGISTERED_TOOLS else "†"
        by_category.setdefault(info.category, []).append(f"`{name}`{mark}")
    lines = [
        "| Category | Default in `standard` mode | Actions |",
        "|----------|----------------------------|---------|",
    ]
    for category, actions in sorted(by_category.items()):
        standard = "yes" if category in _STANDARD_PACKS else "no"
        lines.append(f"| `{category}` | {standard} | {', '.join(actions)} |")
    return "\n".join(lines)


def _has_mem_do_category_table(text: str) -> bool:
    """True when the section holds the expected table as one block: preceded by
    a blank line and followed by one, so an extra, duplicated or split row
    breaks the match instead of being skipped."""
    section = _heading_section(text, "### `mem_do` actions by category")
    # The section is joined from its lines, so it lacks the final newline.
    return f"\n\n{_expected_mem_do_category_table()}\n\n" in section + "\n"


class TestRegistryAndInstallDocs:
    def test_cli_reference_names_every_top_level_command(self) -> None:
        text = _read(_GUIDES / "reference" / "data-config-cli.md")
        section = text.split("## CLI Reference", 1)[1]
        missing = [name for name in sorted(_CLI.commands) if f"`{name}`" not in section]
        assert not missing, f"CLI reference lost top-level commands: {missing}"

    def test_full_mcp_table_matches_current_registry(self) -> None:
        text = _read(_GUIDES / "mcp-clients.md")
        section = text.split("### Available MCP Tools", 1)[1].split("### STM Proxy Tools", 1)[0]
        table = "\n".join(line for line in section.splitlines() if line.startswith("|"))
        documented = set(re.findall(r"\bmem_[a-z0-9_]+\b", table))
        # v0.5.0 (#1619) retired the last compatibility alias, so the
        # registry and the documented table are the same set again — no
        # subtraction, and one count rather than two.
        current = set(_ALL_REGISTERED_TOOLS)
        assert documented == current, (
            f"MCP table drifted; missing={sorted(current - documented)}, "
            f"extra={sorted(documented - current)}"
        )
        assert len(current) == 98
        assert len(_CORE_TOOLS) == 9
        standard = set(_CORE_TOOLS) | {
            f"mem_{name}" for name, info in ACTIONS.items() if info.category in _STANDARD_PACKS
        }
        assert len(standard & set(_ALL_REGISTERED_TOOLS)) == 39

    def test_mem_do_category_table_matches_the_registry(self) -> None:
        """The guide's names for groups of tools are its own (Health, Data, …),
        but ``help`` takes the registry's category names. This table is where a
        reader finds those, so it must be exactly what the registry holds: the
        category, whether ``standard`` mode exposes it by default, and its
        actions, with † on the ones that have no individual tool at all.

        Compared as text, not parsed: a row-matching reader skipped every row it
        could not read (a duplicate with trailing spaces, a row without its outer
        pipes, a broken separator, a blank line ending the table early). Wrapping
        the whole table in a code fence or an HTML comment still passes; nothing
        that changes the registry produces that, so it is not guarded."""
        assert _has_mem_do_category_table(_read(_GUIDES / "reference.md")), (
            "reference.md's mem_do category table drifted from the registry; "
            "expected exactly:\n" + _expected_mem_do_category_table()
        )

    @pytest.mark.parametrize(
        "damage",
        [
            pytest.param(lambda rows: rows + [rows[3] + "  "], id="duplicate-row-trailing-space"),
            pytest.param(lambda rows: rows + ["`extra` | no | `x`"], id="row-without-pipes"),
            pytest.param(lambda rows: rows + ["| **extra** | no | `x` |"], id="bold-category"),
            pytest.param(lambda rows: rows[:1] + ["|---|---|"] + rows[2:], id="broken-separator"),
            pytest.param(lambda rows: rows[:5] + [""] + rows[5:], id="blank-line-splits-table"),
            pytest.param(lambda rows: rows[:4] + rows[5:], id="missing-row"),
        ],
    )
    def test_mem_do_category_table_check_rejects_a_damaged_table(self, damage) -> None:
        text = _read(_GUIDES / "reference.md")
        table = _expected_mem_do_category_table()
        assert text.count(table) == 1
        damaged = "\n".join(damage(table.split("\n")))
        assert not _has_mem_do_category_table(text.replace(table, damaged))

    def test_mem_do_category_table_check_rejects_a_table_under_another_heading(self) -> None:
        text = _read(_GUIDES / "reference.md")
        table = _expected_mem_do_category_table()
        moved = text.replace(table, "## Unrelated reference\n\n" + table)
        assert not _has_mem_do_category_table(moved)

    def test_optional_extras_table_matches_package_metadata(self) -> None:
        with (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").open("rb") as handle:
            project = tomllib.load(handle)["project"]
        expected = set(project["optional-dependencies"])
        guide = _read(_GUIDES / "getting-started.md")
        section = guide.split("#### Optional extras", 1)[1].split("### Option B", 1)[0]
        documented = set(re.findall(r"^\| `([^`]+)` \|", section, re.MULTILINE))
        assert documented == expected

    def test_public_docs_do_not_use_floating_bare_uvx_server(self) -> None:
        blob = "\n".join(_read(doc) for doc in _public_markdown())
        floating_from = re.compile(
            r"--from(?:\s+|[\"']?\s*,\s*[\"'])memtomem"
            r"(?:\s+|[\"']?\s*,\s*[\"'])memtomem-server"
        )
        assert floating_from.search(blob) is None

        with (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").open("rb") as handle:
            version = tomllib.load(handle)["project"]["version"]
        pins = set(re.findall(r"memtomem\[all\]==([0-9]+\.[0-9]+\.[0-9]+)", blob))
        assert pins == {version}

    def test_every_memtomem_version_pin_matches_pyproject(self) -> None:
        """Every pin of the core release in the docs and skills equals pyproject.

        The ``[all]`` check above misses the bare ``memtomem==X.Y.Z`` spelling
        the plugin READMEs use, and those READMEs sit outside
        ``_public_markdown()`` — so a release bump that missed one occurrence
        shipped green (#1923 review nit). Count-independent by design: the
        release bump may add or remove occurrences freely as long as none is
        stale. The spelling-independent check is the one below, which searches
        for the previous release; this one still catches a pin that is wrong in
        some other way (two releases stale, a typo).
        """
        with (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").open("rb") as handle:
            version = tomllib.load(handle)["project"]["version"]
        docs = [
            *_public_markdown(),
            _REPO_ROOT / "plugins" / "memtomem" / "README.md",
            _REPO_ROOT / "packages" / "memtomem-claude-automation-plugin" / "README.md",
            _REPO_ROOT / "packages" / "opencode-memtomem" / "README.md",
            _REPO_ROOT / "packages" / "memtomem-antigravity-plugin" / "README.md",
            _REPO_ROOT / "packages" / "memtomem-cursor-plugin" / "README.md",
            _REPO_ROOT / "packages" / "memtomem-openclaw-bundle" / "README.md",
            _REPO_ROOT / "examples" / "onboarding" / "retry-policy" / "README.md",
            # Workflow sources and every rendered skill: the renderer copies a
            # stale pin verbatim, so its own check passes on a missed bump.
            *(_REPO_ROOT / "packages" / "memtomem-plugin-assets" / "workflows").glob("*.md"),
            *(_REPO_ROOT / "packages").glob("*/skills/*/SKILL.md"),
            *(_REPO_ROOT / "plugins" / "memtomem" / "skills").glob("*/SKILL.md"),
        ]
        spellings = (
            # ``(?<![\w-])`` keeps ``opencode-memtomem==…`` (the npm plugin's
            # own version) from being compared against the Python package.
            r"(?<![\w-])memtomem(?:\[[a-z,]+\])?==([0-9]+\.[0-9]+\.[0-9]+)",
            r"\bupgrade --version[ =]([0-9]+\.[0-9]+\.[0-9]+)",
            # Prose naming the core release ("Use memtomem `X`", "bundling core
            # `X`"); a floor such as "memtomem `0.4.0` and later" is history.
            r"\b(?:memtomem|core) `([0-9]+\.[0-9]+\.[0-9]+)`(?! (?:and|or) later)",
        )
        offenders: list[str] = []
        for doc in docs:
            text = _read(doc)
            for spelling in spellings:
                for match in re.finditer(spelling, text):
                    if match.group(1) != version:
                        rel = doc.relative_to(_REPO_ROOT)
                        offenders.append(f"{rel}: {match.group(0)} (pyproject is {version})")
        assert not offenders, (
            "Stale memtomem version pins (bump missed an occurrence):\n  "
            + "\n  ".join(sorted(set(offenders)))
        )

    def test_no_doc_still_names_the_previous_release(self) -> None:
        """No doc names the previous core release outside ``_PRIOR_RELEASE_MENTIONS``.

        The spelling list above cannot converge — ``# memtomem 0.7.0 use cases``
        and ``The complete v0.7.0 top-level command catalog`` both passed it —
        so this checks the other direction: after a bump, the old version is
        searched for in any spelling (#2888). The previous release comes from
        the CHANGELOG headings; the release preflight refuses a tag whose
        headings disagree with the previous production tag (#2891).

        Scanned: tracked Markdown, notebook cell sources, and tracked example
        Python, whose docstrings and error messages tell a reader which
        release to install (#2892).
        """
        with (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").open("rb") as handle:
            version = tomllib.load(handle)["project"]["version"]
        changelog = _read(_REPO_ROOT / "CHANGELOG.md")
        previous = _load_release_preflight().previous_changelog_release(changelog, version)
        assert previous is not None, f"CHANGELOG.md has no release heading below {version}"

        whole_files = {path for path, fragment, _ in _PRIOR_RELEASE_MENTIONS if fragment is None}
        fragments: dict[str, list[str]] = {}
        for path, fragment, _ in _PRIOR_RELEASE_MENTIONS:
            if fragment is not None:
                fragments.setdefault(path, []).append(fragment)

        mention = _release_mention(previous)
        docs = [
            *_tracked_markdown(),
            *sorted((_REPO_ROOT / "examples" / "notebooks").glob("*.ipynb")),
            *_tracked_example_python(),
        ]
        offenders: list[str] = []
        for doc in docs:
            rel = doc.relative_to(_REPO_ROOT).as_posix()
            if rel in whole_files:
                continue
            for location, line in _doc_lines(doc):
                if _unexempt_mentions(line, mention, fragments.get(rel, [])):
                    offenders.append(f"{location}: {line.strip()}")
        assert not offenders, (
            f"Docs still name the previous release {previous} (pyproject is {version}). "
            "Bump each one, or list it in _PRIOR_RELEASE_MENTIONS with a reason if it is "
            "history:\n  " + "\n  ".join(offenders)
        )

    def test_prior_release_mentions_are_still_in_their_files(self) -> None:
        """Every allowlist entry still names text that exists.

        A reworded line would otherwise leave an entry exempting nothing in
        particular, and a fragment without a version could exempt a mention
        of any release.
        """
        stale: list[str] = []
        for path, fragment, _ in _PRIOR_RELEASE_MENTIONS:
            doc = _REPO_ROOT / path
            if not doc.is_file():
                stale.append(f"{path}: file is gone")
            elif fragment is not None:
                if not _VERSION_IN_FRAGMENT.search(fragment):
                    stale.append(f"{path}: {fragment!r} names no version")
                elif fragment not in _read(doc):
                    stale.append(f"{path}: {fragment!r} is no longer in the file")
        assert not stale, "Stale _PRIOR_RELEASE_MENTIONS entries:\n  " + "\n  ".join(stale)

    def test_previous_release_scan_ignores_spelling_and_neighbours(self) -> None:
        mention = _release_mention("0.7.0")
        # The two spellings that passed the enumerated-spelling guard (#2888).
        assert _unexempt_mentions("# memtomem 0.7.0 use cases", mention, []) == ["0.7.0"]
        assert _unexempt_mentions("The complete v0.7.0 top-level command catalog", mention, []) == [
            "0.7.0"
        ]
        for neighbour in ("10.7.0", "0.7.01", "0.7.0.1", "1.0.7.0"):
            assert _unexempt_mentions(f"see {neighbour} here", mention, []) == []

        floor = "with 0.7.0 or later"
        assert _unexempt_mentions(f"Restore a v4 bundle {floor}.", mention, [floor]) == []
        # A listed floor exempts its own occurrence, not the rest of the line.
        both = f"Restore {floor}; see the complete v0.7.0 catalog"
        assert _unexempt_mentions(both, mention, [floor]) == ["0.7.0"]
        # Exemption must neither hide a real match nor create a missing one.
        assert _unexempt_mentions(f"0.7.0{floor}1", mention, [floor]) == ["0.7.0"]
        assert _unexempt_mentions(f"0.7.{floor}0", mention, [floor]) == []

    def test_previous_release_scan_reads_notebook_sources_only(self, tmp_path: Path) -> None:
        notebook = {
            "cells": [
                {"cell_type": "markdown", "source": "Install memtomem 0.7.0 first."},
                {
                    "cell_type": "code",
                    "source": ["import memtomem\n", "# pinned to 0.7", ".0\n", "x = 1"],
                    "outputs": [{"output_type": "stream", "text": ["0.7.0\n"]}],
                },
            ]
        }
        path = tmp_path / "witness.ipynb"
        path.write_text(json.dumps(notebook), encoding="utf-8")
        rel = "witness.ipynb"
        assert _doc_lines(path, tmp_path) == [
            (f"{rel}#cell0:1", "Install memtomem 0.7.0 first."),
            (f"{rel}#cell1:1", "import memtomem"),
            (f"{rel}#cell1:2", "# pinned to 0.7.0"),
            (f"{rel}#cell1:3", "x = 1"),
        ]

    def test_previous_release_scan_reads_tracked_example_python_only(self, tmp_path: Path) -> None:
        """Every tracked depth under ``examples/``; nothing untracked, nothing outside it."""
        for rel in ("examples/top.py", "examples/a/b/deep.py", "examples/a/notes.txt", "x.py"):
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / rel).write_text("print('0.7.0')\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
        venv = tmp_path / "examples" / "a" / ".venv" / "lib" / "site.py"
        venv.parent.mkdir(parents=True)
        venv.write_text("print('0.7.0')\n", encoding="utf-8")

        found = [
            path.relative_to(tmp_path).as_posix() for path in _tracked_example_python(tmp_path)
        ]
        assert found == ["examples/a/b/deep.py", "examples/top.py"]

    def test_plugin_readme_fresh_env_blocks_have_no_bare_mm(self) -> None:
        """Fresh-machine command blocks in the plugin READMEs pin every call.

        These READMEs open with "on a completely fresh machine or HOME" —
        where ``mm`` is not on ``$PATH`` — so a bare ``mm`` line in a fenced
        block is a copy-paste failure. #1923 fixed the mixed blocks (pinned
        ``mm init``, bare ``mm status``); this pins the fix. Deliberately
        scans ALL fenced blocks, not just the fresh-env ones: both READMEs
        are fresh-machine-focused throughout, and guard-defined scope beats
        an enumerated one.
        """
        offenders: list[str] = []
        for readme in (
            _PLUGIN_README,
            _REPO_ROOT / "plugins" / "memtomem" / "README.md",
        ):
            for line, in_fence in _iter_code_context(_read(readme)):
                if in_fence and re.match(r"\s*(?:uv run )?mm ", line):
                    offenders.append(f"{readme.parent.name}: {line.strip()!r}")
        assert not offenders, (
            "Plugin README fenced blocks invoke bare `mm` (not on PATH on a "
            "fresh machine) — prefix with the pinned uvx form:\n  " + "\n  ".join(offenders)
        )

    def test_bug_report_template_version_placeholder_is_neutral(self) -> None:
        """The issue template's version placeholder stays ``x.y.z``.

        A concrete version (``0.1.33`` until #1922) goes stale immediately and
        invites copy-paste noise in reports.
        """
        template = _read(_REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml")
        # Scope to the memtomem-version input only: the Python-version field
        # legitimately shows a concrete example ("3.12.7").
        block = re.search(r"id: version\n(?:.*\n)*?\s+placeholder: \"([^\"]+)\"", template)
        assert block is not None, "bug_report.yml lost its `id: version` placeholder"
        assert block.group(1) == "x.y.z"

    def test_runtime_setup_surfaces_use_exact_pinned_uvx(self) -> None:
        with (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").open("rb") as handle:
            version = tomllib.load(handle)["project"]["version"]

        portal = _read(
            _REPO_ROOT
            / "packages"
            / "memtomem"
            / "src"
            / "memtomem"
            / "web"
            / "static"
            / "context-portal.js"
        )
        pin = f"memtomem[all]=={version}"
        assert f'--from "{pin}" memtomem-server' in portal
        assert portal.count(f'"{pin}"') == 3
        anyio_guide = _read(_REPO_ROOT / "docs" / "guides" / "anyio-security-update.md")
        assert f'--from "memtomem[onnx]=={version}" python -c' in anyio_guide
        assert "<code>claude mcp add memtomem -- memtomem-server</code>" not in portal
        assert '"command": "memtomem-server"' not in portal
        assert 'command = "memtomem-server"' not in portal


# A ``uvx`` example that names ``memtomem[<extra>]`` can stop before the server starts when uv
# picks a Python older than 3.12, so each one asks for 3.12 the way the plugins' own launch
# does. The scan reads code units -- every fence, indented block and inline code span
# markdown-it-py finds, and the Web UI guide's ``<code>`` bodies -- rather than parsing argv,
# so a respelt ``--from`` or a reordered option cannot slip past it. A unit has to carry one
# ``--python 3.12`` per extra-naming requirement: a second launch pasted into a block that
# already has one flag fails. A shell fence is read one line at a time (``\`` continuations
# joined, comments dropped by ``shlex``), so a flag on one line, or in a comment, cannot cover
# another line; commands chained on one line with ``&&``, ``;`` or ``|`` stay one unit.
# Markdown's raw-HTML ``<code>`` and comments in non-shell fences are not handled: no tracked
# doc has either around these launches. The count does not check where the flag sits either:
# ``--python 3.12`` passed to the launched program (``memtomem-server --python 3.12``, or
# inside a ``python -c`` string) counts as well. Telling uv's options from the program's would
# mean parsing ``uvx`` argv, which this scan deliberately does not do.
#
# Not scanned here: the generated plugin launches, which ``tools/render_plugin_assets.py``
# writes from ``contract.toml`` and its ``--check`` pins; ``mm init``'s own command
# (``test_init_cmd.py``); and the server's printed example, compared whole in
# ``test_server_cli.py``. ``CHANGELOG.md`` quotes earlier commands on purpose.
_UVX = re.compile(r"(?<![\w-])uvx(?![\w-])")
_EXTRA_REQUIREMENT = re.compile(r"memtomem\[[A-Za-z0-9_,\s-]+\]")
# ``--python 3.12``, ``--python=3.12``, and a JSON/TOML array's ``"--python", "3.12"``. The
# value has to end there: ``3.12-dev`` or ``3.12x`` is a different request.
_PYTHON_312 = re.compile(r"--python(?:=|\s+|[\"']\s*,\s*[\"'])3\.12(?=[\"'\s,\]]|$)")
_SHELL_FENCES = frozenset({"bash", "sh", "shell", "zsh", "console"})


def _shell_words(command: str) -> str:
    """*command* as shell words joined by spaces, comments dropped by ``shlex``.

    ``shlex`` knows quoting, so a ``#`` inside a quoted argument stays; a command it cannot
    split (an unbalanced quote) is kept as written."""
    try:
        return " ".join(shlex.split(command, comments=True))
    except ValueError:
        return command


def _shell_commands(block: str, first_line: int) -> list[tuple[int, str]]:
    """``(line, command)`` for each command in a shell block, continuations joined."""
    commands: list[tuple[int, str]] = []
    parts: list[str] = []
    start = first_line
    for offset, raw in enumerate(block.splitlines()):
        if not parts:
            start = first_line + offset
        line = raw.rstrip()
        if line.endswith("\\"):
            parts.append(line[:-1])
            continue
        parts.append(line)
        commands.append((start, _shell_words(" ".join(parts))))
        parts = []
    if parts:
        commands.append((start, _shell_words(" ".join(parts))))
    return commands


def _markdown_code_units(text: str) -> list[tuple[int, str]]:
    """``(line, text)`` of each code unit markdown-it-py finds in *text*, lines 1-based.

    A block's line is its first content line; an inline span's is the first line of the
    paragraph that holds it, since the parser keeps no line map for spans."""
    from markdown_it import MarkdownIt

    units: list[tuple[int, str]] = []
    for token in MarkdownIt("commonmark").parse(text):
        line = token.map[0] + 1 if token.map else 0
        if token.type == "fence":
            info = token.info.split()
            if info and info[0].lower() in _SHELL_FENCES:
                units.extend(_shell_commands(token.content, line + 1))
            else:
                units.append((line + 1, token.content))
        elif token.type == "code_block":
            units.append((line, token.content))
        elif token.type == "inline":
            units.extend(
                (line, child.content)
                for child in token.children or []
                if child.type == "code_inline"
            )
    return units


def _uvx_extra_launch_units() -> list[tuple[str, int, str]]:
    """``(path, line, unit)`` for each code unit running ``uvx`` on ``memtomem[<extra>]``."""
    # Named as well as enumerated: without Git metadata ``_tracked_markdown()`` falls back to
    # the contractual docs, which leave the OpenCode package README out.
    markdown = {*_tracked_markdown(), _REPO_ROOT / "packages" / "opencode-memtomem" / "README.md"}
    sources: list[tuple[Path, list[tuple[int, str]]]] = [
        (path, _markdown_code_units(_read(path)))
        for path in sorted(markdown)
        if path != _REPO_ROOT / "CHANGELOG.md"
    ]
    portal = _read(_PORTAL_JS)
    sources.append(
        (
            _PORTAL_JS,
            [
                (portal.count("\n", 0, match.start()) + 1, match.group(1))
                for match in _PORTAL_CODE.finditer(portal)
            ],
        )
    )
    return [
        (path.relative_to(_REPO_ROOT).as_posix(), line, unit)
        for path, units in sources
        for line, unit in units
        if _UVX.search(unit) and _EXTRA_REQUIREMENT.search(unit)
    ]


class TestUvxExtraLaunchesAskForPython312:
    # The files whose examples #3493 changed. Each has to stay visible to the scan, or a
    # broken unit extractor would pass by finding nothing.
    _EXPECTED_FILES = frozenset(
        {
            "README.md",
            "docs/guides/anyio-security-update.md",
            "docs/guides/getting-started.md",
            "docs/guides/integrations/claude-code.md",
            "docs/guides/integrations/kimi-code.md",
            "docs/guides/integrations/opencode.md",
            "docs/guides/mcp-clients.md",
            "packages/memtomem/src/memtomem/web/static/context-portal.js",
            "packages/opencode-memtomem/README.md",
        }
    )

    def test_every_extra_naming_uvx_example_asks_for_python_312(self) -> None:
        offenders = [
            f"{path}:{line}: {' '.join(unit.split())[:120]}"
            for path, line, unit in _uvx_extra_launch_units()
            if len(_PYTHON_312.findall(unit)) < len(_EXTRA_REQUIREMENT.findall(unit))
        ]
        assert not offenders, (
            "uvx examples naming a memtomem extra without `--python 3.12` (#3493): such a "
            "launch can stop before the server starts when uv picks a Python older than 3.12. "
            'Put `--python 3.12` (array form `"--python", "3.12"`) right after `uvx`:\n  '
            + "\n  ".join(offenders)
        )

    def test_the_scan_sees_every_file_it_guards(self) -> None:
        seen = {path for path, _, _ in _uvx_extra_launch_units()}
        assert self._EXPECTED_FILES <= seen, sorted(self._EXPECTED_FILES - seen)


def _heading_section(text: str, heading: str) -> str:
    """Body under the one heading line equal to *heading*, up to the next heading of the
    same or a higher level. Headings come from markdown-it-py's parse, so a shell comment
    (``# User scope``) inside any fence is not one."""
    from markdown_it import MarkdownIt

    lines = text.splitlines()
    headings = [
        (token.map[0], int(token.tag[1:]))
        for token in MarkdownIt("commonmark").parse(text)
        if token.type == "heading_open" and token.map
    ]
    starts = [(i, level) for i, level in headings if lines[i].rstrip() == heading]
    assert len(starts) == 1, f"{len(starts)} headings equal to {heading!r}; expected exactly one"
    start, level = starts[0]
    end = next((i for i, other in headings if i > start and other <= level), len(lines))
    return "\n".join(lines[start + 1 : end])


_PY312_NEEDS = "a copy of Python 3.12 that uv can find or download"
_PY312_NEEDS_KO = "uv가 찾거나 내려받을 수 있는 Python 3.12"
_PY312_INSTALL = "install Python 3.12"
_PY312_INSTALL_KO = "Python 3.12를 설치"
_PY313_TOOL_INSTALL = "uv tool install --python 3.13"
# 3.13 is an example: a machine that has only 3.14 needs its own version there.
_PY313_REMEDY = (_PY313_TOOL_INSTALL, "with your version in place of `3.13`")
_PY312_OFFLINE = "when offline, uv cannot download"
_PY312_OFFLINE_KO = "오프라인인 uv도 Python을 내려받을"


class TestPython312CommandsSayWhatTheyNeed:
    """Each guide that teaches a ``--python 3.12`` command says, in the section where the
    reader first copies one, that uv has to find or download Python 3.12, and what to do when
    it cannot (#3498): where uv may not download Python on its own, a machine with only a
    newer Python stops with ``No interpreter found for Python 3.12``.

    The table is the placement claim, read against the docs in review; the guard checks each
    row's section exists, holds a ``uvx`` or ``uv tool install`` command passing
    ``--python 3.12`` (the caveat's own mention of the flag does not count, so a row cannot
    pass on a section whose commands are gone), and carries both the requirement and every
    part of the remedy, links included."""

    _ROWS = (
        (
            "README.md",
            "### 1. Install",
            (_PY312_NEEDS, _PY312_OFFLINE, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        # The first screen's install points at the plugin quickstart's store step for the
        # remedy, since installing the CLI with another Python leaves the plugin's server
        # still asking for 3.12.
        (
            "README.md",
            "## Install",
            (_PY312_NEEDS, "(docs/guides/plugin-quickstart.md#2-shared-setup-"),
        ),
        (
            "packages/memtomem/README.md",
            "## Install",
            (_PY312_NEEDS, "/docs/guides/plugin-quickstart.md#2-shared-setup-"),
        ),
        (
            "packages/memtomem/README.md",
            "## Quick Start",
            (_PY312_NEEDS, _PY312_OFFLINE, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        (
            "docs/guides/getting-started.md",
            "## Quickstart",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        (
            "docs/guides/getting-started.md",
            "### Option A: From PyPI (recommended for most users)",
            (_PY312_NEEDS, "(#prerequisites)"),
        ),
        (
            "docs/guides/getting-started.md",
            "## Connect to your AI editor (manual)",
            (_PY312_NEEDS, "(#prerequisites)"),
        ),
        (
            "docs/guides/mcp-clients.md",
            "### Add via command (`local` / `user`)",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        (
            "docs/guides/mcp-clients.md",
            "## 8. OpenCode",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY, '"command": ["memtomem-server"]'),
        ),
        (
            "docs/guides/integrations/claude-code.md",
            "### Option A: Install the safe base plugin",
            (_PY312_NEEDS, _PY312_INSTALL, "(#option-b-register-the-mcp-server-manually)"),
        ),
        (
            "docs/guides/integrations/claude-code.md",
            "#### Add via command (`local` / `user`)",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        # The remedy's exact version pin is checked against the contract in
        # test_plugin_assets.py, beside the guide's other pins.
        (
            "docs/guides/integrations/claude-code.md",
            "## Hooks Automation Setup",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        # The automation bundle's own README, the same install as the guide's section above;
        # its remedy pin is checked in test_plugin_assets.py too. It ships inside the plugin,
        # so it states the remedy rather than linking to a guide section.
        (
            "packages/memtomem-claude-automation-plugin/README.md",
            "# memtomem Automation for Claude Code",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY),
        ),
        (
            "docs/guides/integrations/kimi-code.md",
            "## Register the MCP server",
            (
                _PY312_NEEDS,
                _PY312_INSTALL,
                *_PY313_REMEDY,
                '`"command": "memtomem-server"` with no `args`',
            ),
        ),
        (
            "docs/guides/integrations/opencode.md",
            "### Manual MCP alternative",
            (_PY312_NEEDS, _PY312_INSTALL, *_PY313_REMEDY, '"command": ["memtomem-server"]'),
        ),
        # The plugin path's fallback points at the Getting Started Quickstart (install, store
        # setup, and the other-version remedy) and the manual registration instead of
        # restating their steps here.
        (
            "docs/guides/plugin-quickstart.md",
            "## 2. Shared setup: initialize your user memory store once",
            (
                _PY312_NEEDS,
                _PY312_OFFLINE,
                _PY312_INSTALL,
                "(getting-started.md#quickstart)",
                "register `memtomem-server`",
                "(mcp-clients.md)",
            ),
        ),
        (
            "docs/guides/vibe-coding-getting-started-ko.md",
            "## 2. 공통 준비: 사용자 기억 저장소를 한 번 초기화",
            (
                _PY312_NEEDS_KO,
                _PY312_OFFLINE_KO,
                _PY312_INSTALL_KO,
                "(getting-started.md#quickstart)",
                "`memtomem-server`를 등록",
                "(mcp-clients.md)",
            ),
        ),
    )

    @pytest.mark.parametrize(
        ("path", "heading", "phrases"),
        _ROWS,
        ids=[f"{path}::{heading}" for path, heading, _ in _ROWS],
    )
    def test_section_states_requirement_and_remedy(
        self, path: str, heading: str, phrases: tuple[str, ...]
    ) -> None:
        section = _heading_section(_read(_REPO_ROOT / path), heading)
        assert any(
            _PYTHON_312.search(unit) and (_UVX.search(unit) or "uv tool install" in unit)
            for _, unit in _markdown_code_units(section)
        ), f"{path} {heading!r} teaches no `--python 3.12` command; move the row"
        prose = _unwrapped(section).casefold()  # a phrase may open a sentence
        missing = [phrase for phrase in phrases if phrase.casefold() not in prose]
        assert not missing, f"{path} {heading!r} lacks {missing}"

    # Two options share the README's collapsed "Other install options" under § 5, so a row on
    # that heading would let one option's note stand in for the other's. Each option is
    # checked from its own marker to the next one instead.
    # (start marker, end marker, whether the end marker is unique, launcher, phrases). The end
    # is the first marker after the start; `</details>` also closes later blocks.
    _README_SLICES = (
        (
            '<a id="minimal-install"></a>',
            "**Project-scoped**",
            True,
            "uv tool install",
            (_PY312_NEEDS, "(#1-install)"),
        ),
        (
            "**No install**",
            "</details>",
            False,
            "uvx",
            (_PY312_NEEDS, "(#1-install)", "(docs/guides/mcp-clients.md#1-claude-code)"),
        ),
    )

    @pytest.mark.parametrize(
        ("start", "end", "end_unique", "launcher", "phrases"),
        _README_SLICES,
        ids=["minimal", "no-install"],
    )
    def test_readme_install_option_states_requirement(
        self, start: str, end: str, end_unique: bool, launcher: str, phrases: tuple[str, ...]
    ) -> None:
        readme = _read(_REPO_ROOT / "README.md")
        assert readme.count(start) == 1, start
        if end_unique:
            assert readme.count(end) == 1, end
        begin = readme.index(start)
        stop = readme.find(end, begin)
        assert stop != -1, end
        option = readme[begin:stop]
        assert any(
            _PYTHON_312.search(unit) and launcher in unit
            for _, unit in _markdown_code_units(option)
        ), f"README {start!r} teaches no `{launcher} --python 3.12` command"
        prose = _unwrapped(option).casefold()
        missing = [phrase for phrase in phrases if phrase.casefold() not in prose]
        assert not missing, f"README {start!r} lacks {missing}"

    def test_getting_started_option_a_note_counts_its_commands(self) -> None:
        # The note says "Both `--python 3.12` installs in this section"; the row above only
        # needs one such command to exist.
        section = _heading_section(
            _read(_GUIDES / "getting-started.md"),
            "### Option A: From PyPI (recommended for most users)",
        )
        installs = [
            unit
            for _, unit in _markdown_code_units(section)
            if _PYTHON_312.search(unit) and "uv tool install" in unit
        ]
        assert len(installs) == 2, installs
        assert "Both `--python 3.12` installs in this section" in _unwrapped(section)

    def test_cli_reference_install_line_states_requirement(self) -> None:
        """The CLI reference's install line sits in a section hundreds of lines long, so the
        note is pinned to the paragraph that holds the command."""
        from markdown_it import MarkdownIt

        tokens = MarkdownIt("commonmark").parse(_read(_GUIDES / "reference" / "data-config-cli.md"))
        paragraphs = [
            inline
            for opening, inline in zip(tokens, tokens[1:])
            if opening.type == "paragraph_open" and "Install the CLI:" in inline.content
        ]
        assert len(paragraphs) == 1, len(paragraphs)
        [paragraph] = paragraphs
        spans = [child.content for child in paragraph.children or [] if child.type == "code_inline"]
        assert "uv tool install --python 3.12 'memtomem[all]'" in spans, spans
        prose = _unwrapped(paragraph.content)
        assert _PY312_NEEDS in prose, prose
        assert "(../getting-started.md#prerequisites)" in prose, prose

    def test_getting_started_prerequisite_names_python_312(self) -> None:
        section = _heading_section(_read(_GUIDES / "getting-started.md"), "## Prerequisites")
        assert [_plain(cell) for cell in _table_row(section, "Python 3.12")] == [
            "Python 3.12",
            "[python.org](https://python.org), or let uv download it",
            # ``--system``: without it uv also reports a project ``.venv``'s 3.12, which the
            # ``uvx`` launch does not search.
            "uv python find --system 3.12",
        ]
        assert _PY312_NEEDS in _unwrapped(section)
        assert _PY312_OFFLINE in _unwrapped(section).casefold()
        assert "change `3.12` in the install command to the Python you have" in (
            _unwrapped(section)
        )
        assert _PY313_TOOL_INSTALL in _unwrapped(section)


_CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_LINT_DOCS = (_REPO_ROOT / "CLAUDE.md", _REPO_ROOT / "CONTRIBUTING.md")

# Anchored at the bare ``ruff`` token, not ``uv run ruff``: a doc teaching
# ``uvx ruff check src`` (or ``uv  run`` with doubled spaces) narrows the lint
# just as effectively, so the launcher must not be part of the match. The
# optional ``@…`` absorbs uv's version-qualified requests (``uvx
# ruff@0.15.21 check``), which are the same call in a different coat.
# ``[^\S\n]`` (horizontal space only) keeps a call from swallowing the lines
# below it; continuations are folded to spaces before this runs.
_RUFF_CALL = re.compile(r"(?<![\w-])ruff(?:@[^\s`#;|&\\]+)?((?:[^\S\n]+[^\s`#;|&\\]+)+)")

# Flags known not to change which files ruff walks NOR mask violations, per
# verb. Everything else is reported rather than dropped: modelling ruff's
# option arity here would mean tracking its whole CLI, and the interesting
# flags are exactly the ones that re-scope a call that otherwise carries CI's
# paths (``--exclude``; ``--config``, which can carry an exclude of its own).
# An allowlist is fail-closed for the flags nobody has thought of yet, at the
# cost of a deliberate edit here when the docs legitimately grow a new one.
# ``--diff`` is format-only: for ``check`` it implies fix-only mode and exits
# 0 on violations that have no autofix, so it weakens the documented gate.
_INERT_FLAGS = {
    "check": frozenset({"--fix", "--no-fix"}),
    "format": frozenset({"--check", "--diff"}),
}


class _RuffCall(typing.NamedTuple):
    verb: str  # "check" | "format"
    paths: tuple[str, ...]
    other_flags: tuple[str, ...]


def _ruff_calls(text: str) -> list[_RuffCall]:
    """Every ``ruff check|format`` call, in order, whatever the launcher.

    Backslash continuations are folded first so a call split across lines
    reads as one invocation (same normalisation as
    ``test_documented_mm_flags_resolve``). The first non-flag token after
    ``ruff`` is the verb; matches whose verb is not ``check``/``format``
    (prose like "ruff and tests must pass", other subcommands) are skipped.
    Flags before the verb — ruff's global-option slot, ``ruff --config x
    check`` — are collected the same as flags after it.

    Only the verb's inert flags are dropped; any other flag is kept in
    ``other_flags`` for the caller to reject. A flag's value may therefore
    land in ``paths`` (``--select E`` reads "E" as a path) — harmless,
    because a call carrying an un-inert flag is already an offender.

    ``paths`` is never empty: ruff defaults ``[FILES]`` to ``.``, so a
    pathless call is recorded as ``(".",)`` rather than dropped, which
    would hide ``ruff check --exclude tests``.
    """
    calls: list[_RuffCall] = []
    for args in _RUFF_CALL.findall(text.replace("\\\n", " ")):
        try:
            tokens = shlex.split(args)
        except ValueError as exc:
            raise AssertionError(
                f"Unparseable ruff invocation in a guarded file — {exc}: `ruff{args}`"
            ) from exc
        verb: str | None = None
        paths: list[str] = []
        flags: list[str] = []
        prev_was_flag = False
        for tok in tokens:
            if tok.startswith("-"):
                flags.append(tok.split("=", 1)[0])
                prev_was_flag = True
                continue
            if verb is None:
                if tok in _INERT_FLAGS:
                    verb = tok
                elif not prev_was_flag:
                    # Bare word where the verb should be: prose ("ruff can
                    # check your code") or another subcommand. Not a lint call.
                    break
                # else: a pre-verb flag's space-separated value ("--config
                # custom.toml check"). Skip it — the flag itself is already
                # recorded, and no pre-verb flag is inert, so the call is an
                # offender regardless of what the value says.
            else:
                paths.append(tok)
            prev_was_flag = False
        if verb is None:
            continue
        kept = tuple(f for f in flags if f not in _INERT_FLAGS[verb])
        calls.append(_RuffCall(verb, tuple(paths) or (".",), kept))
    return calls


class TestLintPathsMatchCI:
    """Documented ruff paths must be the paths CI actually lints.

    The `lint` check is required to merge, so a doc that under-scopes it
    hands contributors a command that passes locally and still fails CI,
    with nothing local to reproduce against. That is not hypothetical: an
    external contributor's PR (#1678) went red on a UTF-8 BOM in a file
    under ``packages/memtomem/tests/`` while the then-documented
    ``ruff ... packages/memtomem/src`` reported clean.

    ``ci.yml`` is the source of truth — comparing the two docs against
    each other would pass while both are wrong together.
    """

    def test_ci_still_lints_with_explicit_paths(self) -> None:
        """Anchor: if CI's ruff calls move, the parity test below is void.

        Asserting the shape (one ``check``, one ``format``, same paths, no
        exclusions) is what lets the parity test read CI's path list off a
        single call. Without it, dropping ``format`` from the workflow
        would leave parity passing against a contract CI no longer has.
        """
        calls = _ruff_calls(_read(_CI_WORKFLOW))
        verbs = sorted(call.verb for call in calls)
        assert verbs == ["check", "format"], (
            f"Expected exactly one `ruff check` and one `ruff format` in "
            f"{_CI_WORKFLOW.name}, found {verbs or 'none'}. Update this guard "
            "to match the workflow."
        )
        distinct = {call.paths for call in calls}
        assert len(distinct) == 1, (
            f"ruff check and ruff format --check lint different paths in "
            f"{_CI_WORKFLOW.name}: {sorted(distinct)}. The docs can't mirror both."
        )
        flagged = [call for call in calls if call.other_flags]
        assert not flagged, (
            f"{_CI_WORKFLOW.name} now passes ruff {list(flagged[0].other_flags)}, which may "
            "re-scope the lint. The parity test below compares paths only and would miss it — "
            f"teach {Path(__file__).name} what the flag does before adding it here."
        )

    def test_docs_lint_the_same_paths_as_ci(self) -> None:
        expected = _ruff_calls(_read(_CI_WORKFLOW))[0].paths
        offenders: list[str] = []
        for doc in _LINT_DOCS:
            calls = _ruff_calls(_read(doc))
            if not calls:
                offenders.append(f"{doc.name}: documents no `uv run ruff` command at all")
                continue
            for call in calls:
                shown = " ".join([*call.paths, *call.other_flags])
                if call.paths != expected:
                    offenders.append(f"{doc.name}: `uv run ruff {call.verb} ... {shown}`")
                elif call.other_flags:
                    offenders.append(
                        f"{doc.name}: `uv run ruff {call.verb} ... {shown}` carries CI's paths "
                        f"but adds {list(call.other_flags)}, which may re-scope them"
                    )
        assert not offenders, (
            "Documented ruff paths drifted from the required `lint` CI check.\n"
            f"{_CI_WORKFLOW.name} lints: {' '.join(expected)}\n"
            "Offending call(s):\n  " + "\n  ".join(offenders)
        )

    # The parser is the guard's entire attack surface: every bypass found in
    # review (five rounds' worth) was a parse gap, not a comparison bug. This
    # table pins each one so a parser refactor can't quietly reopen them.
    @pytest.mark.parametrize(
        ("snippet", "expected"),
        [
            # The two real commands the guarded docs actually teach.
            (
                "uv run ruff check packages/memtomem/src packages/memtomem/tests tools",
                [
                    _RuffCall(
                        "check", ("packages/memtomem/src", "packages/memtomem/tests", "tools"), ()
                    )
                ],
            ),
            (
                "uv run ruff format --check a b && echo ok",
                [_RuffCall("format", ("a", "b"), ())],
            ),
            # Inert flags per verb stay invisible; --diff is only inert for
            # format (for check it exits 0 on unfixable violations).
            ("uv run ruff check a --fix", [_RuffCall("check", ("a",), ())]),
            ("uv run ruff check a --no-fix", [_RuffCall("check", ("a",), ())]),
            ("uv run ruff format a --diff", [_RuffCall("format", ("a",), ())]),
            ("uv run ruff check a --diff", [_RuffCall("check", ("a",), ("--diff",))]),
            # Scope-changing flags surface in other_flags whatever the spelling.
            ("ruff check a --exclude=b", [_RuffCall("check", ("a",), ("--exclude",))]),
            ("ruff check a --config=x.toml", [_RuffCall("check", ("a",), ("--config",))]),
            ("ruff --config x.toml check a", [_RuffCall("check", ("a",), ("--config",))]),
            ("ruff check a --select E", [_RuffCall("check", ("a", "E"), ("--select",))]),
            # Pathless calls default to ".", never vanish.
            ("ruff check --exclude=tests", [_RuffCall("check", (".",), ("--exclude",))]),
            # Launcher and spacing variants are all the same call.
            ("uvx ruff check a", [_RuffCall("check", ("a",), ())]),
            ("uvx ruff@0.15.21 check a", [_RuffCall("check", ("a",), ())]),
            ("uv tool run ruff@0.15.21 check a", [_RuffCall("check", ("a",), ())]),
            ("uv  run ruff check a", [_RuffCall("check", ("a",), ())]),
            # Continuations fold into one call.
            ("uv run ruff check \\\n    a \\\n    b", [_RuffCall("check", ("a", "b"), ())]),
            # Prose and non-lint subcommands are not calls.
            ("ruff and tests must pass to merge", []),
            ("ruff rule F821", []),
            ("`ruff` alone in backticks", []),
            ("run ruff check locally", [_RuffCall("check", ("locally",), ())]),
        ],
    )
    def test_parser_pins_reviewed_spellings(self, snippet: str, expected: list[_RuffCall]) -> None:
        assert _ruff_calls(snippet) == expected

    def test_parser_reports_unparseable_call_with_fragment(self) -> None:
        with pytest.raises(AssertionError, match=r"No closing quotation.*unterminated"):
            _ruff_calls('uv run ruff check "unterminated')


class TestNoPrivateRepoRefsInCliHelp:
    """``mm ... --help`` must not point users at a private repository.

    ``memtomem-docs`` is a private repo. Internal module docstrings may cite
    it — those are read by contributors with access — but anything Click
    renders into ``--help`` reaches every installed user, and a reference
    they cannot open is a dead end at exactly the moment they went looking
    for more detail. Found in ``mm session start --help`` during an
    end-to-end scenario pass; the fix points at the public guides instead.

    Deliberately scoped to help text, not the whole source tree: this guard
    protects the user-visible surface without forbidding the internal
    citations that keep design rationale traceable.
    """

    @staticmethod
    def _walk(cmd: click.Command, path: tuple[str, ...] = ()):
        yield path, cmd
        if isinstance(cmd, click.Group):
            for name, sub in cmd.commands.items():
                yield from TestNoPrivateRepoRefsInCliHelp._walk(sub, path + (name,))

    def test_no_private_doc_path_in_any_command_help(self) -> None:
        offenders = []
        for path, cmd in self._walk(_CLI):
            texts = [cmd.help, cmd.short_help, getattr(cmd, "epilog", None)]
            texts += [getattr(param, "help", None) for param in cmd.params]
            if any("memtomem-docs" in (text or "") for text in texts):
                offenders.append("mm " + " ".join(path) if path else "mm")
        assert not offenders, (
            "CLI help text references the private ``memtomem-docs`` repo, "
            "which installed users cannot open. Cite a file under "
            "``docs/guides/`` instead, or move the reference into a "
            f"non-help docstring. Offenders: {sorted(offenders)}"
        )

    @staticmethod
    def _rendered_offenders(root: click.Command, root_name: str = "mm") -> list[str]:
        # Contexts must be built with ``make_context`` (a bare ``Context``
        # skips ``context_settings``, hiding e.g. ``show_default`` text) and
        # rendered wide (Click wraps at hyphens, so at terminal width the
        # literal ``memtomem-docs`` can split across lines and dodge a
        # substring check).
        offenders = []

        def visit(cmd: click.Command, path: tuple[str, ...], parent) -> None:
            ctx = cmd.make_context(
                path[-1] if path else root_name,
                [],
                parent=parent,
                resilient_parsing=True,
                terminal_width=10_000,
                max_content_width=10_000,
            )
            if "memtomem-docs" in cmd.get_help(ctx):
                offenders.append(f"{root_name} " + " ".join(path) if path else root_name)
            if isinstance(cmd, click.Group):
                for name, sub in cmd.commands.items():
                    visit(sub, path + (name,), ctx)

        visit(root, (), None)
        return offenders

    def test_no_private_doc_path_in_rendered_help(self) -> None:
        # The attribute scan above misses text Click synthesizes at render
        # time — a string ``deprecated=`` on a command lands only in
        # ``cmd.deprecated`` yet renders as ``(DEPRECATED: ...)`` in --help.
        # Rendering each command's help covers every such surface at once.
        offenders = self._rendered_offenders(_CLI)
        assert not offenders, (
            "Rendered ``--help`` output references the private "
            "``memtomem-docs`` repo, which installed users cannot open. "
            "Cite a file under ``docs/guides/`` instead — and check text "
            "Click composes itself, e.g. a ``deprecated=`` message. "
            f"Offenders: {sorted(offenders)}"
        )

    def test_rendered_scan_catches_click_synthesized_text(self) -> None:
        # Regression for two false negatives in the first cut of the scan:
        # a command-level ``deprecated=`` string (lives only in
        # ``cmd.deprecated``), and a default surfaced via
        # ``context_settings={"show_default": True}`` (invisible to a bare
        # ``click.Context``). Both must be flagged.
        @click.group()
        def root() -> None:
            pass

        @root.command(deprecated="see memtomem-docs/x.md", help="words " * 30)
        def dep() -> None:
            pass

        @root.command(context_settings={"show_default": True})
        @click.option("--src", default="memtomem-docs/private", help="Source")
        def sd(src: str) -> None:
            pass

        assert {"mm dep", "mm sd"} <= set(self._rendered_offenders(root))


class TestEmbeddingResetRunbooks:
    """Every documented ``apply-current`` must name ``--force`` nearby (#2115).

    ``mm embedding-reset --mode apply-current`` drops the vectors but leaves
    the chunk rows and their content hashes, so a plain ``mm index`` matches
    all of them, reports ``unchanged``, and writes nothing. A runbook that
    stops at the reset therefore reads as complete while leaving the store on
    BM25 alone.

    Positive form on purpose: hunting for *bad* re-index lines also flags
    prose that merely names ``mm index`` (a process to stop, or an
    explanation of this very trap). Requiring the remedy to appear near the
    destructive command has no such ambiguity.

    The scope is every tracked Markdown file **under ``docs/guides``**, swept
    rather than listed: the two files that carried this bug
    (``reference/operations.md`` and ``mcp-clients.md``) would both have been
    missing from any hand-kept list, and a guide added tomorrow is covered the
    day it lands. Files outside that tree are excluded on purpose —
    ``CHANGELOG.md`` and ``tools/**`` reports name the same command as a
    record of what happened, and rewriting those to read like instructions
    would falsify the history they exist to keep.
    """

    #: Lines after an ``apply-current`` mention in which the remedy must appear.
    _WINDOW = 12

    #: The remedy, matched as a *command* rather than as a loose flag.
    #:
    #: A bare ``--force`` search passes on anything in the window that happens
    #: to carry the flag — ``mm gc --force`` is a different command doing a
    #: different thing — and ``force=true`` as a substring passes on
    #: ``force=trueish``. ``--force-unsafe`` is the redaction-bypass flag and
    #: restores no vectors at all. ``--reassign-namespaces`` implies force and
    #: does re-embed, so it counts.
    _REMEDY_RE = re.compile(
        r"mm index\b[^\n]*--force(?![\w-])"
        r"|--force(?![\w-])[^\n]*\bmm index\b"
        r"|mm index\b[^\n]*--reassign-namespaces\b"
        r"|mem_index\([^\n]*force\s*=\s*true(?![\w])"
    )

    def test_every_apply_current_mention_names_the_forced_reindex(self) -> None:
        offenders: list[str] = []
        # ``docs/guides`` is the instructional surface — the place a reader
        # copies commands from. ``CHANGELOG.md`` and ``tools/**`` reports name
        # the same command as a record of what happened, which is not a
        # runbook and must not be rewritten to read like one.
        guides = [p for p in _tracked_markdown() if _GUIDES in p.parents]
        assert guides, "no tracked guide Markdown found — the scope query broke"
        for path in guides:
            lines = _read(path).splitlines()
            for line_no, line in enumerate(lines, start=1):
                if "apply-current" not in line and "apply_current" not in line:
                    continue
                # Documentation *of the warning schema's* ``fix`` field quotes
                # the value the code emits; it is describing a payload, not
                # instructing a recovery.
                if '"fix":' in line or line.lstrip().startswith("| `fix`"):
                    continue
                window = "\n".join(lines[line_no - 1 : line_no - 1 + self._WINDOW])
                if self._REMEDY_RE.search(window):
                    continue
                offenders.append(f"{path.relative_to(_REPO_ROOT)}:{line_no}: {line.strip()}")
        assert not offenders, (
            "a documented `embedding-reset --mode apply-current` does not name the "
            "forced re-index within "
            f"{self._WINDOW} lines; a plain re-index after it writes no vectors:\n"
            + "\n".join(offenders)
        )

    @pytest.mark.parametrize(
        "line",
        [
            "mm index --force ~/notes",
            "mm index ~/notes --force",
            "uv run mm index --force <memory_dir>",
            "mm index --reassign-namespaces <memory_dir>",
            'mem_index(path="~/notes", force=true)',
        ],
    )
    def test_a_real_remedy_satisfies_the_guard(self, line: str) -> None:
        assert self._REMEDY_RE.search(line)

    @pytest.mark.parametrize(
        "line",
        [
            # The redaction-bypass flag. Restores no vectors, and contains
            # ``--force`` as a substring.
            "mm index --force-unsafe ~/notes",
            # A different command that happens to take the same flag.
            "mm gc orphan-sources --force",
            # ``force=true`` as a substring of something else.
            "mem_index(path='~/notes', force=trueish)",
            # The flag with no command anywhere near it.
            "pass --force to re-run",
            # The bug this guard exists for.
            "mm index ~/notes",
        ],
    )
    def test_a_non_remedy_does_not_satisfy_the_guard(self, line: str) -> None:
        assert not self._REMEDY_RE.search(line)


def test_security_policy_supports_the_shipped_minor() -> None:
    """SECURITY.md promises that only the latest published minor is supported,
    so its table has to move with the package version. A release bump that
    leaves the table behind promises fixes for a line that no longer gets
    them — and silently drops the one that does."""
    import re
    import tomllib

    pyproject = _REPO_ROOT / "packages" / "memtomem" / "pyproject.toml"
    version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    major, minor, *_ = version.split(".")

    policy = (_REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\|\s*([^|]+?)\s*\|\s*(Yes|No)\s*\|", policy, re.M)
    supported = [ver for ver, verdict in rows if verdict == "Yes"]
    unsupported = [ver for ver, verdict in rows if verdict == "No"]

    assert supported == [f"{major}.{minor}.x"], (
        f"SECURITY.md marks {supported} supported; package version is {version}"
    )
    # Read from the table too, not matched as free text: a stale "No" row would
    # otherwise pass on an unrelated mention of the version elsewhere in the file.
    assert unsupported == [f"< {major}.{minor}"], (
        f"SECURITY.md marks {unsupported} unsupported; package version is {version}"
    )


class TestInitPresetDocsMatchPresetSpecs:
    """The README preset sentence and the getting-started preset table name the
    embedding model each ``mm init`` preset writes.

    Both drifted when the presets moved to ``multilingual-e5-small``: README kept
    advertising ``bge-small-en-v1.5`` / ``bge-m3`` while the source wrote E5. The
    check reads each preset's *own* clause or row, by label — English and Korean
    share one model string, so a file-wide membership test would pass on a single
    correct mention while the other preset stayed wrong.
    """

    @staticmethod
    def _named_models(text: str) -> set[str]:
        """Every known ONNX model *text* names, as its short alias.

        Matched on identifier boundaries rather than inside backticks, so a
        model named in plain prose still counts, and a full fastembed id
        (``intfloat/multilingual-e5-small``) is reported as its alias. Link
        destinations are dropped first (only the visible text is a claim), and a
        period ends a name unless another identifier character follows it, so a
        sentence-final ``bge-m3.`` still counts.
        """
        from memtomem.embedding.aliases import ONNX_EMBEDDER_MODELS

        text = re.sub(r"\]\([^)]*\)", "]", text)
        names = {alias: alias for alias in ONNX_EMBEDDER_MODELS}
        names.update({full_id: alias for alias, (full_id, *_) in ONNX_EMBEDDER_MODELS.items()})
        return {
            alias
            for name, alias in names.items()
            if re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.\w)", text)
        }

    @staticmethod
    def _readme_clause(label: str) -> str:
        """The ``**label** (…)`` clause in README's preset picker paragraph.

        The picker paragraph is found by structure — the one paragraph holding a
        clause for every preset label — not by its wording, and paragraphs are
        whitespace-normalized first, so rewording or re-wrapping cannot hide it.
        The install section's ``**Minimal** (BM25-only, ~40 MB)`` size note
        names only one preset and stays out.
        """

        def clauses(paragraph: str, name: str) -> list[str]:
            return re.findall(rf"\*\*{re.escape(name)}\*\* \(([^)]*)\)", paragraph)

        pickers = [
            paragraph
            for paragraph in map(_unwrapped, _read(_README).split("\n\n"))
            if all(clauses(paragraph, spec.label) for spec in PRESETS.values())
        ]
        assert len(pickers) == 1, f"README has {len(pickers)} preset picker paragraphs"
        found = clauses(pickers[0], label)
        assert len(found) == 1, f"README picker has {len(found)} clauses for {label!r}"
        return found[0]

    @staticmethod
    def _guide_row(label: str) -> str:
        cells = _table_row(_read(_GUIDES / "getting-started.md"), label)
        return " | ".join(cells[1:])

    @pytest.mark.parametrize("surface", ["readme", "getting-started"])
    @pytest.mark.parametrize("preset", sorted(PRESETS))
    def test_preset_description_names_the_preset_model(self, preset: str, surface: str) -> None:
        spec = PRESETS[preset]  # type: ignore[index]
        text = (
            self._readme_clause(spec.label) if surface == "readme" else self._guide_row(spec.label)
        )

        named = self._named_models(text)
        if spec.provider == "none":
            assert named == set(), f"{surface}: {spec.label} names {sorted(named)}"
            assert "BM25" in text, f"{surface}: {spec.label} does not say BM25"
            assert re.search(r"no (model )?downloads?", text), (
                f"{surface}: {spec.label} does not say it needs no download"
            )
        else:
            assert named == {spec.model}, (
                f"{surface}: {spec.label} names {sorted(named)}; the preset writes {spec.model!r}"
            )

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("ONNX `multilingual-e5-small` + reranker", {"multilingual-e5-small"}),
            ("multilingual-e5-small + bge-m3.", {"multilingual-e5-small", "bge-m3"}),
            ("[multilingual-e5-small](#bge-m3)", {"multilingual-e5-small"}),
            ("intfloat/multilingual-e5-small", {"multilingual-e5-small"}),
            ("multilingual-e5-small.onnx", set()),
        ],
    )
    def test_named_models_reads_visible_names_on_boundaries(
        self, text: str, expected: set[str]
    ) -> None:
        assert self._named_models(text) == expected


class TestRegistryManifest:
    """Pin the MCP registry record to the package it claims to publish.

    Every failure mode here is invisible until ``mcp-publisher publish``
    rejects the record — which happens *after* a release has already gone to
    PyPI, because the ownership marker is read from the released package
    description. These assertions move that feedback to CI.
    """

    _MARKER = "<!-- mcp-name: io.github.memtomem/memtomem -->"
    _SCHEMA_PREFIX = "https://static.modelcontextprotocol.io/schemas/"
    # ServerDetail.description in the published schema.
    _DESCRIPTION_MAX = 100
    # ServerDetail.name in the published schema.
    _NAME_PATTERN = re.compile(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")

    @staticmethod
    @pytest.fixture(scope="class")
    def manifest() -> dict[str, typing.Any]:
        path = _REPO_ROOT / "server.json"
        assert path.is_file(), "server.json is the registry record; publishing needs it in-repo"
        loaded = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        return loaded

    def test_pypi_readme_carries_the_ownership_marker_verbatim(self) -> None:
        """PyPI namespace ownership is proven by this exact comment."""
        assert self._MARKER in _PYPI_README.read_text(encoding="utf-8")

    def test_manifest_name_matches_the_readme_marker(self, manifest: dict[str, typing.Any]) -> None:
        """A mismatch here is the documented cause of an ownership rejection."""
        assert (
            manifest["name"]
            == self._MARKER.removeprefix("<!-- mcp-name:").removesuffix("-->").strip()
        )

    def test_manifest_name_matches_the_schema_pattern(
        self, manifest: dict[str, typing.Any]
    ) -> None:
        assert self._NAME_PATTERN.match(manifest["name"])

    def test_description_fits_the_schema_limit(self, manifest: dict[str, typing.Any]) -> None:
        """``description`` is capped at 100 characters; prose edits overrun it."""
        description = manifest["description"]
        # ``len()`` alone would accept a list or dict of 1-100 entries, so a
        # schema-invalid description could clear every guard here.
        assert isinstance(description, str), f"description is {type(description).__name__}"
        assert 0 < len(description) <= self._DESCRIPTION_MAX, (
            f"server.json description is {len(description)} chars, "
            f"over the schema's {self._DESCRIPTION_MAX}"
        )

    def test_schema_is_pinned_to_a_dated_revision(self, manifest: dict[str, typing.Any]) -> None:
        """The registry is in preview; an unpinned schema silently shifts."""
        schema = manifest["$schema"]
        assert schema.startswith(self._SCHEMA_PREFIX)
        assert re.search(r"/\d{4}-\d{2}-\d{2}/server\.schema\.json$", schema), schema

    @classmethod
    def _pypi_package(cls, manifest: dict[str, typing.Any]) -> dict[str, typing.Any]:
        """The one record for our own distribution, selected the same way everywhere."""
        packages = [
            row
            for row in manifest["packages"]
            if isinstance(row, dict)
            and row.get("registryType") == "pypi"
            and row.get("identifier") == "memtomem"
        ]
        assert len(packages) == 1, f"expected one pypi memtomem package, found {len(packages)}"
        return packages[0]

    def test_manifest_publishes_the_pypi_distribution_over_stdio(
        self, manifest: dict[str, typing.Any]
    ) -> None:
        """The record must point at the distribution a client can actually run."""
        assert self._pypi_package(manifest)["transport"]["type"] == "stdio"

    def test_every_package_entry_passes_the_release_shape_check(
        self, manifest: dict[str, typing.Any]
    ) -> None:
        """Shape-check every entry, through the release path's own validator.

        ``_pypi_package`` selects by ``registryType`` and ``identifier``, so a
        malformed sibling is not rejected — it simply fails to be selected and
        is never looked at again. ``{}`` is the cheap demonstration: it is a
        dict, it clears every ``isinstance`` sweep in this class, and it left
        the positional projection below still equal to ``["serve"]``.

        This calls ``tools/release_preflight.py`` rather than restating its
        rules. A transcribed copy had already drifted inside one change: it
        read only the selected pypi package, and let ``runtimeArguments: {}``
        through an ``or []`` that the release path refuses. Running the same
        function here means the release gate and this guard cannot disagree
        about what a well-formed record is — the property worth having, since
        this one fails on a PR and that one fails at tag time.
        """
        preflight = _load_release_preflight()
        for position, row in enumerate(manifest["packages"]):
            assert isinstance(row, dict), f"packages[{position}] is {row!r}"
            preflight._check_package_shape(row, f"packages[{position}]", _SERVER_JSON)

    def test_the_record_launches_the_server_not_the_cli(
        self, manifest: dict[str, typing.Any]
    ) -> None:
        """A client runs ``uvx memtomem`` plus these arguments.

        The distribution's console script is the CLI, so without the ``serve``
        subcommand the record starts a process that prints help and exits — a
        dead server for every registry-driven install. ``packageArguments``
        entries are objects, not bare strings: a string list is schema-invalid
        and is rejected at publish time, long after the release has shipped.

        The two tests above hold the shape this one then reads; keeping them
        separate means a malformed entry names itself instead of surfacing
        here as a confusing projection mismatch.
        """
        arguments = self._pypi_package(manifest)["packageArguments"]
        assert [a for a in arguments if not isinstance(a, dict)] == [], arguments
        positional = [a.get("value") for a in arguments if a.get("type") == "positional"]
        assert positional == ["serve"], positional

    def test_manifest_version_tracks_the_package_version(
        self, manifest: dict[str, typing.Any]
    ) -> None:
        """Release preflight enforces this at tag time; this catches it earlier."""
        pyproject = tomllib.loads(
            (_REPO_ROOT / "packages" / "memtomem" / "pyproject.toml").read_text(encoding="utf-8")
        )
        expected = pyproject["project"]["version"]
        assert manifest["version"] == expected
        # Select by identifier too: picking "the first pypi row" would read a
        # stale memtomem version the moment a second pypi package is listed.
        assert self._pypi_package(manifest)["version"] == expected


# ===========================================================================
# Manual MCP registrations expose the `harvest` workflow's tool (#2972).
#
# The plugins' `harvest` workflow needs `mem_update_coverage` outside `topic`
# mode, and a server prunes it unless it is launched with MEMTOMEM_EXTRA_TOOLS.
# A manual registration copied from the docs, the Web UI's setup guide or the
# server's terminal help is often the server that workflow talks to (Codex and
# OpenCode keep a manual `memtomem` entry over the plugin's; the skills-only
# reconciliation keeps it on purpose). Every registration found there is
# classified: it carries the contract's value, or it is listed in
# `_REGISTRATION_EXEMPT` with a reason. An unclassified one fails, so a new
# example has to be decided, not merely written.
# ===========================================================================

# Whitespace, not one space: a shell continuation can fall anywhere in the
# prefix, and joining it leaves a run of blanks.
_CLI_ADD = re.compile(r"\b(claude|agy)\s+mcp\s+add\b")
_PORTAL_JS = _SRC / "web" / "static" / "context-portal.js"
_PORTAL_BRANCH = re.compile(r"runtimeName === '([a-z]+)'")
_PORTAL_CODE = re.compile(r"<code>(.*?)</code>", re.DOTALL)
_EXTRA_TOOLS_KEY = "MEMTOMEM_EXTRA_TOOLS"


class _Registration(typing.NamedTuple):
    source: str  # repo-relative path, or "stdio-help"
    section: str  # nearest Markdown heading, the portal's runtime branch, or ""
    kind: str  # "cli" | "json" | "toml"
    ordinal: int  # 1-based among this (source, section, kind)
    text: str
    valid: bool | None  # None: the block names memtomem but does not parse
    lead: str  # prose between the section's heading and this registration


def _expected_extra_tools() -> str:
    tools = _plugin_contract()["core"]["extra_tools"]
    assert tools, "contract lists no extra tools; every check below would be vacuous"
    return ",".join(tools)


def _cli_registration(command: str, expected: str) -> bool | None:
    """None when *command* is not a memtomem registration, else whether it is valid.

    Claude Code's ``-e`` is variadic, so the pair must come before the ``--``
    that ends it; ``agy`` rejects a flag after the server name, so there the pair
    must come before ``memtomem``.
    """
    match = _CLI_ADD.search(command)
    if match is None:
        return None
    try:
        tokens = shlex.split(command[match.start() :])
    except ValueError:
        return False
    args = tokens[3:]
    end = args.index("--") if "--" in args else len(args)
    options = args[:end]
    if "memtomem" not in options:
        return None
    if match.group(1) == "agy":
        options = options[: options.index("memtomem")]
    pair = f"{_EXTRA_TOOLS_KEY}={expected}"
    return any(
        flag in ("-e", "--env") and value == pair
        for flag, value in zip(options, options[1:], strict=False)
    )


def _memtomem_entries(node: object) -> list[dict]:
    found: list[dict] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "memtomem" and isinstance(value, dict) and "command" in value:
                found.append(value)
            else:
                found.extend(_memtomem_entries(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_memtomem_entries(item))
    return found


def _json_entry_valid(entry: dict, expected: str) -> bool:
    """The variable under the key this entry's client reads.

    OpenCode's local server takes ``command`` as one argv list and its
    variables under ``environment``; every other JSON client here takes a
    ``command`` string and ``env``. A variable under the other client's key is
    not read, so it does not count.
    """
    key = "environment" if isinstance(entry.get("command"), list) else "env"
    variables = entry.get(key)
    return isinstance(variables, dict) and variables.get(_EXTRA_TOOLS_KEY) == expected


def _block_registrations(block: str, expected: str) -> list[tuple[str, bool | None]]:
    """``(kind, valid)`` for every memtomem registration in one code block."""
    stripped = block.strip()
    if stripped.startswith("{"):
        if '"memtomem"' not in stripped:
            return []
        try:
            entries = _memtomem_entries(json.loads(stripped))
        except json.JSONDecodeError:
            return [("json", None)]
        return [("json", _json_entry_valid(entry, expected)) for entry in entries]
    if "[mcp_servers.memtomem]" in stripped:
        try:
            entry = tomllib.loads(stripped)["mcp_servers"]["memtomem"]
        except (tomllib.TOMLDecodeError, KeyError):
            return [("toml", None)]
        return [("toml", entry.get("env", {}).get(_EXTRA_TOOLS_KEY) == expected)]
    found: list[tuple[str, bool | None]] = []
    for line in re.sub(r"\\\n\s*", " ", block).splitlines():
        valid = _cli_registration(line.lstrip("# "), expected)
        if valid is not None:
            found.append(("cli", valid))
    return found


_Found = tuple[str, str, bool | None, str, str]  # section, kind, valid, text, lead


def _number(source: str, items: list[_Found]) -> list[_Registration]:
    counts: dict[tuple[str, str], int] = {}
    out: list[_Registration] = []
    for section, kind, valid, text, lead in items:
        counts[(section, kind)] = counts.get((section, kind), 0) + 1
        ordinal = counts[(section, kind)]
        out.append(_Registration(source, section, kind, ordinal, text, valid, lead))
    return out


def _markdown_registrations(text: str, source: str, expected: str) -> list[_Registration]:
    """Registrations in one Markdown document, found by a CommonMark parser.

    markdown-it-py (a declared runtime dependency) yields every code block —
    backtick or tilde fences, indented blocks, fences inside lists and
    blockquotes — and every inline code span, multi-line ones and those in
    headings included, so the scan has no Markdown construct of its own to get
    wrong. Raw HTML is the one place Markdown leaves code to the author: a
    ``<code>`` element in an HTML block or inline HTML is read too.
    """
    import html

    from markdown_it import MarkdownIt

    tokens = MarkdownIt("commonmark").parse(text)
    items: list[_Found] = []
    section = ""
    lead: list[str] = []

    def add_block(block: str) -> None:
        found = _block_registrations(block, expected)
        items.extend((section, kind, valid, block, " ".join(lead)) for kind, valid in found)

    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            section = tokens[index + 1].content
            lead = []
        elif token.type in ("fence", "code_block"):
            add_block(token.content)
        elif token.type == "html_block":
            for match in _PORTAL_CODE.finditer(token.content):
                add_block(html.unescape(match.group(1)))
        elif token.type == "inline":
            if tokens[index - 1].type != "heading_open":
                lead.append(token.content)
            html_code: list[str] | None = None
            for child in token.children or []:
                if child.type == "html_inline" and re.match(r"<code\b", child.content):
                    html_code = []
                elif child.type == "html_inline" and child.content == "</code>":
                    if html_code is not None:
                        add_block(html.unescape("".join(html_code)))
                    html_code = None
                elif html_code is not None:
                    html_code.append(child.content)
                elif child.type == "code_inline":
                    valid = _cli_registration(child.content, expected)
                    if valid is not None:
                        items.append((section, "cli", valid, child.content, " ".join(lead)))
    return _number(source, items)


def _portal_registrations(expected: str) -> list[_Registration]:
    import html

    text = _read(_PORTAL_JS)
    branches = [(m.start(), m.group(1)) for m in _PORTAL_BRANCH.finditer(text)]
    items: list[_Found] = []
    for match in _PORTAL_CODE.finditer(text):
        section = next((name for pos, name in reversed(branches) if pos < match.start()), "")
        block = html.unescape(match.group(1))
        items.extend((section, k, v, block, "") for k, v in _block_registrations(block, expected))
    return _number(_PORTAL_JS.relative_to(_REPO_ROOT).as_posix(), items)


def _stdio_help_registrations(expected: str) -> list[_Registration]:
    import contextlib
    import io

    from memtomem.server import _print_direct_stdio_help

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        _print_direct_stdio_help()
    help_text = buffer.getvalue()
    items: list[_Found] = [
        ("", k, v, help_text, "") for k, v in _block_registrations(help_text, expected)
    ]
    return _number("stdio-help", items)


# Markdown outside the contractual docs that holds a manual registration. Named as well as
# enumerated: without Git metadata ``_tracked_markdown()`` falls back to the contractual docs
# and would skip these. A checkout test keeps the list complete.
_REGISTRATION_README_FALLBACK = (
    _REPO_ROOT / "packages" / "memtomem-antigravity-plugin" / "README.md",
    _REPO_ROOT / "packages" / "opencode-memtomem" / "README.md",
)


def _all_registrations() -> list[_Registration]:
    expected = _expected_extra_tools()
    docs = [
        p
        for p in sorted({*_tracked_markdown(), *_REGISTRATION_README_FALLBACK})
        if p.name != "CHANGELOG.md" and "docs/adr/" not in p.as_posix()
    ]
    found: list[_Registration] = []
    for path in docs:
        source = path.relative_to(_REPO_ROOT).as_posix()
        found.extend(_markdown_registrations(_read(path), source, expected))
    found.extend(_portal_registrations(expected))
    found.extend(_stdio_help_registrations(expected))
    return found


_NO_WORKFLOW = (
    "client without memtomem's `harvest` workflow: the variable would add a tool nothing calls"
)
_SHARED = "client-neutral env example; the sentence above it says when to keep the variable"
_MCP_CLIENTS = "docs/guides/mcp-clients.md"
_REGISTRATION_EXEMPT: dict[tuple[str, str, str, int], str] = {
    ("docs/guides/integrations/claude-desktop.md", "macOS", "json", 1): _NO_WORKFLOW,
    ("docs/guides/integrations/claude-desktop.md", "Windows", "json", 1): _NO_WORKFLOW,
    (
        "docs/guides/integrations/cursor.md",
        "Global Configuration (Applies to All Projects)",
        "json",
        1,
    ): _NO_WORKFLOW,
    (_MCP_CLIENTS, "2. Cursor", "json", 1): _NO_WORKFLOW,
    (_MCP_CLIENTS, "3. Windsurf", "json", 1): _NO_WORKFLOW,
    (_MCP_CLIENTS, "4. Claude Desktop", "json", 1): _NO_WORKFLOW,
    (_MCP_CLIENTS, "5. Gemini CLI", "json", 1): _NO_WORKFLOW,
    # The agy plugin and its workflows are a CLI surface; the IDE reads its own file.
    (_MCP_CLIENTS, "Antigravity IDE", "json", 1): _NO_WORKFLOW,
    (_MCP_CLIENTS, "Common Configuration Options", "json", 1): _SHARED,
    (_MCP_CLIENTS, "Changing the Embedding Model", "json", 1): _SHARED,
    ("docs/guides/llm-providers.md", "MCP Config Example", "json", 1): _SHARED,
}


@pytest.fixture(scope="module")
def registrations() -> list[_Registration]:
    return _all_registrations()


class TestManualRegistrationsExposeTheUpdateTool:
    @staticmethod
    def _key(r: _Registration) -> tuple[str, str, str, int]:
        return (r.source, r.section, r.kind, r.ordinal)

    def test_every_registration_carries_the_variable_or_is_exempt(
        self, registrations: list[_Registration]
    ) -> None:
        offenders = [
            f"{r.source} [{r.section}] {r.kind} #{r.ordinal}: "
            + ("does not parse" if r.valid is None else f"no {_EXTRA_TOOLS_KEY}")
            for r in registrations
            if not r.valid and self._key(r) not in _REGISTRATION_EXEMPT
        ]
        assert not offenders, (
            f"Manual memtomem registrations without {_EXTRA_TOOLS_KEY}="
            f"{_expected_extra_tools()} (#2972). Add it (claude: `-e` before `--`; "
            "agy: `-e` before the name; JSON `env`/`environment`; Codex `env = {…}`), "
            "or list the block in _REGISTRATION_EXEMPT with a reason:\n  " + "\n  ".join(offenders)
        )

    def test_every_exemption_names_a_registration_still_without_it(
        self, registrations: list[_Registration]
    ) -> None:
        unexplained = {self._key(r) for r in registrations if not r.valid}
        stale = sorted(set(_REGISTRATION_EXEMPT) - unexplained)
        assert not stale, f"Exemptions that match no registration lacking the variable: {stale}"

    def test_shared_examples_say_when_to_keep_the_variable(
        self, registrations: list[_Registration]
    ) -> None:
        """The prose a reader reads before copying the block says when to keep it."""
        sentence = f'`"{_EXTRA_TOOLS_KEY}": "{_expected_extra_tools()}"`'
        shared = {key for key, reason in _REGISTRATION_EXEMPT.items() if reason == _SHARED}
        assert shared, "no shared example is exempt; this check would be vacuous"
        checked = [r for r in registrations if self._key(r) in shared]
        assert len(checked) == len(shared)
        for r in checked:
            assert sentence in _unwrapped(r.lead), self._key(r)

    def test_discovery_is_not_vacuous(self, registrations: list[_Registration]) -> None:
        """Each source keeps finding what it found when the guard was written.

        Floors, not exact counts, so a new valid example needs no edit here; a
        scan that silently stops reading a source drops below them.
        """
        portal = _PORTAL_JS.relative_to(_REPO_ROOT).as_posix()
        valid = [r for r in registrations if r.valid]
        markdown = [r for r in valid if r.source.endswith(".md")]
        assert sum(r.kind == "cli" for r in markdown) >= 11
        assert sum(r.kind == "json" for r in markdown) >= 8
        assert sum(r.kind == "toml" for r in markdown) >= 1
        assert {(r.section, r.kind) for r in valid if r.source == portal} == {
            ("claude", "cli"),
            ("antigravity", "json"),
            ("codex", "toml"),
        }
        assert [(r.kind, r.valid) for r in registrations if r.source == "stdio-help"] == [
            ("cli", True)
        ]

    def test_the_export_fallback_finds_every_tracked_registration(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A tree without Git metadata scans every registration a checkout scans (#3499).

        Without a repository ``_tracked_markdown()`` falls back to the contractual docs, so a
        registration outside them and outside ``_REGISTRATION_README_FALLBACK`` goes unchecked in
        a source export, where it can also bring a count in the test above below its floor. The
        fallback may find more (a local untracked guide), never less.
        """
        if _tracked_files("*.md") is None:
            pytest.skip("no Git metadata: there is no tracked list to compare the fallback with")

        def key(r: _Registration) -> tuple[str, str, str, int, bool | None]:
            return (r.source, r.section, r.kind, r.ordinal, r.valid)

        tracked = {key(r) for r in _all_registrations()}
        calls: list[tuple[str, ...]] = []

        def no_repository(*pathspecs: str, root: Path = _REPO_ROOT) -> None:
            calls.append(pathspecs)
            return None

        monkeypatch.setitem(globals(), "_tracked_files", no_repository)
        fallback = {key(r) for r in _all_registrations()}
        assert any("*.md" in pathspecs for pathspecs in calls), (
            "the scan did not enumerate Markdown through _tracked_files; this check is vacuous"
        )
        missing = sorted(tracked - fallback)
        assert not missing, (
            "Registrations a checkout scans but a tree without Git metadata does not; add their "
            "file to _REGISTRATION_README_FALLBACK:\n  " + "\n  ".join(map(str, missing))
        )

    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("claude mcp add memtomem -s user -e K=V -- memtomem-server", True),
            ("claude mcp add -s user -e K=V memtomem -- memtomem-server", True),
            ("claude mcp add memtomem --env K=V -- memtomem-server", True),
            ("claude mcp add memtomem -s user -- memtomem-server", False),
            ("claude mcp add -s user memtomem -- memtomem-server", False),
            ("claude mcp add memtomem -- memtomem-server -e K=V", False),
            ("claude mcp add memtomem -e K=other -- memtomem-server", False),
            ("agy mcp add -e K=V memtomem memtomem-server", True),
            ("agy mcp add memtomem -e K=V memtomem-server", False),
            ("claude mcp add other -- memtomem-server", None),
            ("claude mcp remove memtomem -s user", None),
        ],
    )
    def test_cli_classification(self, command: str, expected: bool | None) -> None:
        assert _cli_registration(command.replace("K=", f"{_EXTRA_TOOLS_KEY}="), "V") is expected

    @pytest.mark.parametrize(
        ("entry", "expected"),
        [
            ({"command": "memtomem-server", "env": {_EXTRA_TOOLS_KEY: "V"}}, True),
            ({"command": "memtomem-server", "environment": {_EXTRA_TOOLS_KEY: "V"}}, False),
            ({"command": ["uvx", "memtomem-server"], "environment": {_EXTRA_TOOLS_KEY: "V"}}, True),
            ({"command": ["uvx", "memtomem-server"], "env": {_EXTRA_TOOLS_KEY: "V"}}, False),
            ({"command": "memtomem-server", "env": {_EXTRA_TOOLS_KEY: "W"}}, False),
            ({"command": "memtomem-server", "env": "x"}, False),
        ],
    )
    def test_json_reads_the_key_its_client_reads(self, entry: dict, expected: bool) -> None:
        assert _json_entry_valid(entry, "V") is expected

    @pytest.mark.parametrize(
        "markdown",
        [
            "# S\n\n~~~json\n" + '{"x": {"memtomem": {"command": "m"}}}' + "\n~~~\n",
            "# S\n\n> ```json\n> " + '{"x": {"memtomem": {"command": "m"}}}' + "\n> ```\n",
            "# S\n\n1. Step\n\n   ```bash\n   claude mcp add memtomem -- m\n   ```\n",
            "# S\n\n    claude mcp add memtomem -- m\n",
            "# S\n\nRun `claude mcp add\nmemtomem -- m` once.\n",
            "# S\n\n```sh\nclaude \\\n  mcp add memtomem -- m\n```\n",
            "# S\n\n<pre><code>claude mcp add memtomem -- m</code></pre>\n",
            "# S\n\nRun <code>claude mcp add memtomem -- m</code> once.\n",
            "# S `claude mcp add memtomem -- m`\n",
        ],
        ids=["tilde", "blockquote", "list", "indented", "multiline-span", "split-prefix"]
        + ["html-block", "inline-html", "heading-span"],
    )
    def test_every_markdown_code_construct_is_scanned(self, markdown: str) -> None:
        """A registration lacking the variable is found wherever Markdown can put it."""
        found = _markdown_registrations(markdown, "x.md", "V")
        assert [r.valid for r in found] == [False]
        assert found[0].section.startswith("S")

    def test_a_continued_command_is_one_registration(self) -> None:
        block = (
            "claude mcp add memtomem -s user \\\n"
            f"  -e {_EXTRA_TOOLS_KEY}=V \\\n"
            "  -- memtomem-server"
        )
        assert _block_registrations(block, "V") == [("cli", True)]
        assert _block_registrations(block.replace("=V", "=W"), "V") == [("cli", False)]

    def test_a_block_that_does_not_parse_is_reported(self) -> None:
        broken_json = '{"mcpServers": {"memtomem": {"command": "x",}}}'
        assert _block_registrations(broken_json, "V") == [("json", None)]
        assert _block_registrations("[mcp_servers.memtomem]\ncommand = ", "V") == [("toml", None)]


def test_remote_inference_docs_name_every_classified_provider() -> None:
    """The "What leaves your machine" section names every network provider id
    the endpoint classifier knows, and points at the status block it feeds."""
    from memtomem.inference_endpoints import _KNOWN_NETWORK_PROVIDERS

    text = _read(_REPO_ROOT / "docs" / "guides" / "configuration.md")
    start = text.index("## What leaves your machine")
    section = text[start : text.index("\n## ", start + 1)]
    providers = set().union(*_KNOWN_NETWORK_PROVIDERS.values())
    missing = sorted(p for p in providers if f"`{p}`" not in section and f"={p}`" not in section)
    assert missing == []
    assert "Remote inference endpoints" in section


class TestRecallUntilBoundaryDocs:
    """A date-only ``until`` includes the period it names; only a datetime is exclusive.

    ``_parse_recall_date(..., end_of_period=True)`` advances ``2026-10-23`` to
    ``2026-10-24T00:00Z`` before the ``created_at < until`` comparison, so a
    surface calling every ``until`` "exclusive" leads an agent to pass the day
    after the range it means and silently get one extra day (#3070). The CLI
    help is pinned in ``test_cli.py``; these pin the other two surfaces.
    """

    def test_reference_table_row_describes_both_boundaries(self) -> None:
        text = _read(_GUIDES / "reference" / "core-memory-tools.md")
        start = text.index("### `mem_recall`")
        section = text[start : text.index("\n## ", start)]
        description = _table_row(section, "until")[1]
        assert description == (
            "End date. A date-only value includes that whole period (UTC); "
            "a full datetime is exclusive"
        )

    def test_mem_recall_docstring_describes_both_boundaries(self) -> None:
        from memtomem.server.tools.recall import mem_recall

        doc = mem_recall.__doc__ or ""
        lines = [line.strip() for line in doc.splitlines() if line.strip().startswith("until:")]
        assert lines == ["until: Date-only includes UTC period; full datetime exclusive"]


# ── shared daemon guide ↔ source (#3381) ─────────────────────────────────────

_SHARED_GUIDE = _GUIDES / "shared-daemon.md"
_ANY = ".+"


def _source_tree(relative: str) -> ast.Module:
    return ast.parse(_read(_SRC / relative))


def _evaluated(node: ast.expr) -> object:
    """A literal, a tuple of literals or a product of numbers; ``ValueError`` otherwise."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str)):
        return node.value
    if isinstance(node, ast.Tuple):
        return tuple(_evaluated(element) for element in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
        left, right = _evaluated(node.left), _evaluated(node.right)
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return left * right
    raise ValueError(ast.dump(node))


def _constant(tree: ast.Module, name: str) -> object:
    """The value of the one module-level ``name = <literal>`` assignment."""
    values = [
        _evaluated(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and [t.id for t in node.targets if isinstance(t, ast.Name)] == [name]
    ]
    assert len(values) == 1, f"{len(values)} module-level assignments to {name}"
    return values[0]


def _numbers(tree: ast.Module) -> dict[str, int | float]:
    found: dict[str, int | float] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                try:
                    value = _evaluated(node.value)
                except ValueError:
                    continue
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    found[target.id] = value
    return found


def _pattern(node: ast.expr, numbers: dict[str, int | float]) -> str:
    """A regex for the text *node* builds: literal parts escaped, the rest ``.+``.

    A placeholder that formats a module-level number is rendered with its
    value, so a documented ``10 s`` is compared, not waved through.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return re.escape(node.value)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(re.escape(str(value.value)))
                continue
            assert isinstance(value, ast.FormattedValue)
            inner = value.value
            if isinstance(inner, ast.Name) and inner.id.isupper():
                # A constant the message formats has to be one this module
                # assigns as a number; anything else would match any text.
                assert inner.id in numbers, f"{inner.id} is not a module-level number"
                spec = ""
                if isinstance(value.format_spec, ast.JoinedStr):
                    spec = "".join(
                        str(p.value)
                        for p in value.format_spec.values
                        if isinstance(p, ast.Constant)
                    )
                parts.append(re.escape(format(numbers[inner.id], spec)))
            else:
                parts.append(_ANY)
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _pattern(node.left, numbers) + _pattern(node.right, numbers)
    return _ANY


def _fstring_pattern(tree: ast.Module, anchor: str) -> str:
    """The pattern of the one f-string in *tree* whose literal text contains *anchor*."""
    numbers = _numbers(tree)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            literal = "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))
            if anchor in literal:
                found.add(_pattern(node, numbers))
    assert len(found) == 1, f"{len(found)} f-strings contain {anchor!r}"
    return found.pop()


def _guide_section(heading: str) -> str:
    text = _read(_SHARED_GUIDE)
    start = text.index(f"\n## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def _first_cells(section: str) -> list[str]:
    """The first cell of every body row of the one table in *section*."""
    rows = [line for line in section.splitlines() if line.startswith("|")]
    assert len(rows) >= 3, "no table with a body row"
    assert set(rows[1].replace("|", "").strip()) <= {"-", " ", ":"}, rows[1]
    return [row.strip().strip("|").split("|")[0].strip() for row in rows[2:]]


def _code_span(cell: str) -> str:
    assert cell.startswith("`") and cell.endswith("`") and cell.count("`") == 2, cell
    return cell[1:-1]


def _unmatched(patterns: list[str], texts: list[str]) -> tuple[list[str], list[str]]:
    """Patterns no text matches, and texts no pattern matches."""
    no_text = [p for p in patterns if not any(re.fullmatch(p, t) for t in texts)]
    no_pattern = [t for t in texts if not any(re.fullmatch(p, t) for p in patterns)]
    return no_text, no_pattern


def _option_keyword(tree: ast.Module, option: str, keyword: str) -> list[ast.expr]:
    """The *keyword* argument of every ``add_argument(option, ...)`` call in *tree*."""
    return [
        kw.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == option
        for kw in node.keywords
        if kw.arg == keyword
    ]


class TestSharedDaemonGuideMatchesSource:
    """``docs/guides/shared-daemon.md`` quotes numbers, field names and messages.

    Each is read out of the guide and compared with the value the source
    holds, taken from the source text so the comparison does not depend on
    what the platform can import. Messages are compared as templates: the
    literal text must agree, and a formatted value may be anything unless it
    is a module-level number, which is rendered.
    """

    def test_every_reason_a_session_does_not_join_has_a_row_and_the_reverse(self) -> None:
        bridge = _source_tree("_bridge.py")
        numbers = _numbers(bridge)
        produced: list[ast.expr] = [
            node.args[0]
            for node in ast.walk(bridge)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_Fallback"
        ]
        for function in bridge.body:
            if isinstance(function, ast.FunctionDef) and function.name in (
                "run_bridge",
                "_config_error",
            ):
                produced.extend(
                    node.value
                    for node in ast.walk(function)
                    if isinstance(node, ast.Return) and node.value is not None
                )
        patterns = [_pattern(node, numbers) for node in produced]
        # Reasons built elsewhere and passed on. Each is accounted for below;
        # a new one has to be classified here before the guide can be right.
        passed_on = {ast.unparse(n) for n, p in zip(produced, patterns) if p == _ANY}
        assert passed_on == {"exc.summary", "_config_error(exc)", "str(exc)"}
        direct = [p for p in patterns if p != _ANY]
        assert len(direct) >= 12, "the collection found too few reasons to be right"

        store = _source_tree("_store_identity.py")
        raised = [
            node
            for node in ast.walk(store)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "StoreNotShareable"
        ]
        summaries = [_pattern(call.args[1], {}) for call in raised if len(call.args) == 2]
        assert len(summaries) == 3
        assert _ANY not in summaries, "a summary that is not a literal would match any row"
        # The one call without a summary re-raises a relative-path refusal that
        # only a daemon turns on; a bridge checks relative paths itself, first.
        assert [len(call.args) for call in raised].count(1) == 1

        expected = direct + summaries
        section = _guide_section("Why a session did not join")
        rows = [_code_span(cell) for cell in _first_cells(section)]
        no_row, no_source = _unmatched(expected, rows)
        assert not no_row, f"reasons with no row in the guide: {no_row}"
        assert not no_source, f"guide rows no source produces: {no_source}"
        assert len(rows) == len(expected)

    def test_the_compared_fields_are_the_admission_fields(self) -> None:
        admission = _source_tree("_admission.py")
        section = _guide_section("What has to match")
        cells = _first_cells(section)
        assert tuple(_code_span(cell) for cell in cells) == _constant(admission, "FIELDS")
        env_row = _table_row(section, "env")[1]
        prefixes = _constant(admission, "_ENV_PREFIXES")
        assert isinstance(prefixes, tuple) and prefixes
        assert re.findall(r"`([A-Z]+_)\*`", env_row) == [str(p).upper() for p in prefixes]

    def test_the_idle_timeout_is_the_daemons_default(self) -> None:
        daemon = _source_tree("server/daemon.py")
        default = _constant(daemon, "DEFAULT_IDLE_TIMEOUT_S")
        assert isinstance(default, float) and default == int(default)
        seconds = str(int(default))
        bound = _option_keyword(daemon, "--idle-timeout", "default")
        assert [ast.unparse(node) for node in bound] == ["DEFAULT_IDLE_TIMEOUT_S"]

        stated = re.findall(r"(?i)after (\d+) seconds with no connection", _read(_SHARED_GUIDE))
        assert stated and set(stated) == {seconds}
        reference = " ".join(_read(_GUIDES / "reference" / "data-config-cli.md").split())
        assert re.findall(r"idle timeout (\d+) s by default", reference) == [seconds]
        helps = _option_keyword(_source_tree("_server_entry.py"), "--idle-timeout", "help")
        assert len(helps) == 1 and isinstance(helps[0], ast.Constant)
        assert re.findall(r"default (\d+);", str(helps[0].value)) == [seconds]

    def test_the_two_size_limits_are_the_bridges_and_the_daemons(self) -> None:
        limits = _guide_section("Limits")
        mib = 1024 * 1024
        buffer_limit = _constant(_source_tree("_bridge.py"), "BUFFER_LIMIT")
        frame_limit = _constant(_source_tree("server/daemon.py"), "FRAME_LIMIT")
        assert isinstance(buffer_limit, int) and buffer_limit % mib == 0
        assert isinstance(frame_limit, int) and frame_limit % mib == 0
        assert re.findall(r"\*\*More than (\d+) MiB waiting in either direction", limits) == [
            str(buffer_limit // mib)
        ]
        assert re.findall(r"One message from the client larger than (\d+) MiB", limits) == [
            str(frame_limit // mib)
        ]

    def test_the_name_rule_is_the_name_pattern(self) -> None:
        compiled = [
            node.value.args[0].value
            for node in _source_tree("_daemon_paths.py").body
            if isinstance(node, ast.Assign)
            and [t.id for t in node.targets if isinstance(t, ast.Name)] == ["NAME_PATTERN"]
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.args[0], ast.Constant)
        ]
        assert len(compiled) == 1
        shape = re.fullmatch(r"\[a-z0-9\]\[a-z0-9-\]\{0,(\d+)\}", compiled[0])
        assert shape is not None, compiled[0]
        stated = re.findall(
            r"is 1 to (\d+) characters from `a-z`, `0-9` and `-`, starting with a letter or\s+"
            r"digit",
            _read(_SHARED_GUIDE),
        )
        assert stated == [str(1 + int(shape.group(1)))]

    def test_the_status_lines_have_the_shapes_mem_status_prints(self) -> None:
        status = _source_tree("server/tools/status_config.py")
        templates = [
            _fstring_pattern(status, " connection(s))"),
            _fstring_pattern(status, " not joined ("),
        ]
        # Both lines open with the daemon's name; the guide's daemon is ``main``,
        # so the name is compared too instead of matching any text.
        assert all(template.startswith(_ANY) for template in templates)
        shapes = [template.replace(_ANY, "main", 1) for template in templates]
        widths = {
            node.args[0].value
            for node in ast.walk(status)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "ljust"
            and isinstance(node.func.value, ast.Constant)
            and node.func.value.value == "Shared daemon:"
            and isinstance(node.args[0], ast.Constant)
        }
        assert len(widths) == 1
        key = "Shared daemon:".ljust(widths.pop())
        lines = [
            line
            for line in _guide_section("Check that a session joined").splitlines()
            if line.startswith("Shared daemon:")
        ]
        assert len(lines) == 2 and all(line.startswith(key) for line in lines)
        no_line, no_shape = _unmatched(shapes, [line[len(key) :] for line in lines])
        assert not no_line and not no_shape, (no_line, no_shape)

    @pytest.mark.parametrize(
        ("module", "anchor", "quotation"),
        [
            (
                "cli/doctor_cmd.py",
                " shared daemon(s) running: ",
                r"`(\d+ shared daemon\(s\) running: [^`]+)`",
            ),
            (
                "cli/doctor_cmd.py",
                " bridge(s))",
                r"running: (main \(pid \d+, \d+ bridge\(s\)\))`",
            ),
            ("cli/daemon_cmd.py", "stopped  pid=", r"prints `(stopped [^`]+)`"),
            ("cli/daemon_cmd.py", "  started=", r"\n(main  running  pid=\S+  started=\S+)\n"),
            (
                "cli/_liveness.py",
                " is running; stop it with ",
                r"\n  (Shared daemon .+ is running; stop it with .+)\n",
            ),
        ],
    )
    def test_quoted_command_output_has_the_shape_the_command_prints(
        self, module: str, anchor: str, quotation: str
    ) -> None:
        found = re.findall(quotation, _read(_SHARED_GUIDE))
        assert len(found) == 1, f"{len(found)} quotations in the guide"
        shape = _fstring_pattern(_source_tree(module), anchor)
        assert re.fullmatch(shape, found[0]), (shape, found[0])

    def test_the_grace_default_is_the_commands(self) -> None:
        daemon = _CLI.commands["daemon"]
        assert isinstance(daemon, click.Group)
        defaults = [p.default for p in daemon.commands["stop"].params if p.name == "grace"]
        assert len(defaults) == 1 and defaults[0] == int(defaults[0])
        stated = re.findall(r"after `--grace` seconds \(default (\d+)\)", _read(_SHARED_GUIDE))
        assert stated == [str(int(defaults[0]))]

    def test_the_usage_errors_are_the_parsers(self) -> None:
        entry = _source_tree("_server_entry.py")
        errors = [
            _pattern(node.args[0], {})
            for node in ast.walk(entry)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "error"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "parser"
        ]
        about_sharing = [
            p for p in errors if any(o in p for o in ("shared", "daemon", "idle\\-timeout"))
        ]
        assert len(about_sharing) == 4
        section = _guide_section("Usage errors")
        bullets = re.findall(r"^- `(--[^`]+)`$", section, flags=re.MULTILINE)
        no_bullet, no_error = _unmatched(about_sharing, bullets)
        assert not no_bullet and not no_error, (no_bullet, no_error)
        quoted = re.findall(r"^- a name that .*\(`([^`]+)`\)$", section, flags=re.MULTILINE)
        assert len(quoted) == 1
        # The quoted words are part of the one message the name check raises.
        assert _fstring_pattern(entry, f" {quoted[0]}: ")

    def test_every_server_command_line_in_the_guide_parses(self) -> None:
        from memtomem._server_entry import parse_server_args

        blocks = re.findall(r"```bash\n(.*?)```", _read(_SHARED_GUIDE), flags=re.DOTALL)
        parsed = []
        for line in "".join(blocks).splitlines():
            words = shlex.split(line, comments=True)
            if "memtomem-server" in words:
                parsed.append(parse_server_args(words[words.index("memtomem-server") + 1 :]))
        assert [(args.shared, args.daemon, args.idle_timeout) for args in parsed] == [
            ("main", None, None),
            (None, "main", 0.0),
        ]


class TestExistingStoreIsNotReinitialized:
    """A store set up only through ``config.d`` or ``MEMTOMEM_*`` has no ``config.json``,
    so ``mm status`` calls it not configured, and the ``config.json`` that ``mm init``
    writes replaces what the fragments set (#3517). Both quickstarts send that reader to
    a preview and to the connected plugin's status check instead of to init.
    ``test_cli_status_without_config_json.py`` pins the behaviour this advice relies on.
    """

    _LOCALES = {
        _PLUGIN_QUICKSTART: {
            "step": "## 2. Shared setup: initialize your user memory store once",
            "json_branch": "In `~/.memtomem/config.json`",
            "fragment_branch": "Only in `~/.memtomem/config.d/`",
            "row": "| The store is reported as not initialized |",
            "no_init": "run neither command",
            "row_no_init": "do not initialize",
            "row_fresh": "On a new store,",
            "confirm": "the plugin's status check",
            "confirm_what": (
                "confirm that its database path and user-tier write destination "
                "(`User sources`) match the ones your settings name"
            ),
            "checklist": (
                "or an existing store's database path and user-tier write "
                "destination were confirmed"
            ),
        },
        _VIBE_GUIDE: {
            "step": "## 2. 공통 준비: 사용자 기억 저장소를 한 번 초기화",
            "json_branch": "예전 초기화가 쓴 `~/.memtomem/config.json`",
            "fragment_branch": "`~/.memtomem/config.d/` fragment나 `MEMTOMEM_*` 환경 변수에만",
            "row": "| 저장소가 초기화되지 않았다고 나옴 |",
            "no_init": "두 명령 모두 실행하지 않습니다",
            "row_no_init": "초기화하지 마세요",
            "row_fresh": "새 저장소라면",
            "confirm": "플러그인 status 확인",
            "confirm_what": (
                "database path와 사용자 계층 쓰기 경로(`User sources`)가 설정에 적은 값인지 확인하세요"
            ),
            "checklist": "초기화했거나, 기존 저장소의 database path와 사용자 계층 쓰기 경로를 확인했다",
        },
    }

    @staticmethod
    def _preview() -> str:
        version = _plugin_contract()["core"]["version"]
        return f"uvx --python 3.12 --from 'memtomem[onnx]=={version}' mm config show"

    @pytest.mark.parametrize("path", list(_LOCALES), ids=lambda p: p.name)
    def test_shared_setup_names_fragment_and_env_stores(self, path: Path) -> None:
        words = self._LOCALES[path]
        section = _heading_section(_read(path), words["step"])
        flat = " ".join(section.split())
        # The final check is the connected server's status, which reports both the
        # database path and the user-tier write destination (`User sources`, #3531).
        for phrase in (words["confirm"], words["confirm_what"]):
            assert phrase in flat, f"{path.name} step 2 lost {phrase!r}"
        assert self._preview() in _fenced_commands(section), f"{path.name} lost the preview"
        # The refusal has to sit in the fragment/variable branch, not anywhere in the step:
        # moved to the config.json branch, it would leave fragment stores told nothing.
        bullets = re.findall(r"^- (.*?)(?=^- |\n\n|\Z)", section, re.MULTILINE | re.DOTALL)
        by_lead = {
            lead: [" ".join(b.split()) for b in bullets if b.startswith(words[lead])]
            for lead in ("json_branch", "fragment_branch")
        }
        assert [len(found) for found in by_lead.values()] == [1, 1], by_lead
        fragment = by_lead["fragment_branch"][0]
        for phrase in ("MEMTOMEM_", words["no_init"], "memtomem is not configured"):
            assert phrase in fragment, f"{path.name} fragment branch lost {phrase!r}"
        assert words["no_init"] not in by_lead["json_branch"][0]

    @pytest.mark.parametrize("path", list(_LOCALES), ids=lambda p: p.name)
    def test_troubleshooting_row_sends_existing_stores_away_from_init(self, path: Path) -> None:
        words = self._LOCALES[path]
        rows = [line for line in _read(path).splitlines() if line.startswith(words["row"])]
        assert len(rows) == 1, f"{path.name}: {len(rows)} not-initialized rows"
        # Split at the fresh-store marker: init may appear only after it, and the
        # existing-store branch before it must carry the preview and the refusal.
        assert rows[0].count(words["row_fresh"]) == 1, f"{path.name} lost the fresh-store branch"
        existing, fresh = rows[0].split(words["row_fresh"])
        for phrase in (
            "config.d/",
            "MEMTOMEM_",
            words["row_no_init"],
            "mm config show",
            "(#2-",
            words["confirm"],
        ):
            assert phrase in existing, f"{path.name} existing-store branch lost {phrase!r}"
        assert "mm init" not in existing, f"{path.name} offers init to an existing store"
        assert "mm init ... --mcp skip" in fresh, f"{path.name} lost the fresh-store init"

    @pytest.mark.parametrize("path", list(_LOCALES), ids=lambda p: p.name)
    def test_checklist_accepts_a_confirmed_existing_store(self, path: Path) -> None:
        items = [
            line
            for line in _read(path).splitlines()
            if line.startswith("- [ ] ") and "--mcp skip" in line
        ]
        assert len(items) == 1, f"{path.name}: {len(items)} store checklist items"
        assert self._LOCALES[path]["checklist"] in items[0]


class TestCoexistenceCheckTimingPerHost:
    """The Codex and Antigravity checks compare manual entries with the installed plugin's
    bundled server, so before installation they have nothing to compare; the Claude check
    reads the current directory's registrations (#3517).
    ``test_mcp_coexistence.py::test_check_before_plugin_install_has_no_bundled_server_to_compare``
    pins the first half."""

    @staticmethod
    def _bullet(section: str, lead: str) -> str:
        matches = re.findall(
            rf"^- {re.escape(lead)}(.*?)(?=^- |\n\n|\Z)", section, re.MULTILINE | re.DOTALL
        )
        assert len(matches) == 1, f"{len(matches)} bullets start with {lead!r}"
        return " ".join(matches[0].split())

    def test_each_host_says_when_its_check_is_meaningful(self) -> None:
        section = _heading_section(
            _read(_GUIDES / "mcp-clients.md"), "## Keep manual MCP and plugin skills"
        )
        claude = self._bullet(section, "**Claude Code:**")
        assert "from the project root" in claude
        assert "repeat it after installing" in claude
        hosts = self._bullet(section, "**Antigravity CLI and Codex CLI:**")
        assert "after installing the plugin" in hosts
        assert "before starting a new session or thread" in hosts
        assert "only a manual entry named `memtomem`" in hosts


class TestExternalEditsGuideStatesTheOutcomePerLayer:
    """A rejected section is not handled alike by every layer the Web UI re-reads (#3591).

    ``GET /api/config`` re-reads strictly for ``config.json`` and tolerantly for
    ``config.d`` fragments, so the guide must not file it with the loads that
    tolerate a rejected section, and must give each layer its own outcome.
    ``test_web_config_load_diagnostics.py`` measures both outcomes; this pins the
    wording that states them. Every lookup asserts it found its target first, so
    a deleted bullet fails instead of passing the content checks vacuously.
    """

    _HEADING = "### External edits while the Web UI is running"

    @classmethod
    def _section(cls) -> str:
        return _heading_section(_read(_CONFIGURATION_GUIDE), cls._HEADING)

    @staticmethod
    def _sub_bullet(section: str, lead: str) -> str:
        # The lead may wrap anywhere a space is, so it is matched on the raw text
        # with ``\s+`` between its words and only then collapsed.
        lead_pattern = r"\s+".join(re.escape(word) for word in lead.split())
        matches = re.findall(
            rf"^[ \t]+- {lead_pattern}(.*?)(?=^\s*- |\n\n|\Z)", section, re.MULTILINE | re.DOTALL
        )
        assert len(matches) == 1, f"{len(matches)} sub-bullets start with {lead!r}"
        return " ".join(matches[0].split())

    def test_get_api_config_is_not_filed_with_the_tolerant_loads(self) -> None:
        bullets = re.findall(
            r"^- (Other loads \(.*?)(?=^- |\n\n|\Z)", self._section(), re.MULTILINE | re.DOTALL
        )
        assert len(bullets) == 1, f"{len(bullets)} bullets start with 'Other loads ('"
        bullet = _unwrapped(bullets[0])
        match = re.match(r"Other loads \(([^)]*)\)", bullet)
        assert match, "the guide lost its 'Other loads (...)' list"
        assert "GET /api/config" not in match.group(1)
        # The parenthetical alone survives a reversed claim about what those loads do.
        assert "keep running on the values the section would have replaced" in bullet
        assert "report the rejected section and its reason" in bullet

    def test_a_config_json_section_fails_the_reread(self) -> None:
        bullet = self._sub_bullet(self._section(), "**`config.json`**")
        assert "the re-read fails" in bullet
        assert "returns the section and the reason as `config_reload_error`" in bullet
        assert "saves are refused (HTTP 409)" in bullet
        assert "`config_load_warnings`" not in bullet

    def test_a_fragment_section_is_skipped_when_the_reread_otherwise_succeeds(self) -> None:
        bullet = self._sub_bullet(self._section(), "**`config.d` fragment**")
        # The claim is conditional: a fragment edit also re-reads a still-invalid
        # ``config.json``, and the loader is fatal for a read-only protection request.
        # Each outcome is pinned as the clause that states it, so a bullet that keeps
        # the field names but reverses what they report fails.
        assert "When the re-read otherwise succeeds" in bullet
        assert "lists the section and the reason in `config_load_warnings`" in bullet
        clause = "the rejection by itself leaves `config_reload_error` empty and saves not refused"
        assert clause in bullet
        assert "so one that is still invalid has the outcome of the `config.json` item" in bullet
        # The exception's own outcome, not just the link that names it.
        assert "describes, which is fatal in a fragment too" in bullet
        link = re.search(r"\(#([^)]+)\)", bullet)
        assert link, "the fragment bullet lost its link to the read_only_memory_dirs exception"
        assert link.group(1) in _anchors(_read(_CONFIGURATION_GUIDE))
        assert "read_only_memory_dirs" in link.group(1)


_KOREAN_GUIDE = _GUIDES / "korean-keyword-search.md"
# Every plugin or skill bundle whose server lacks the ``korean`` extra, and Kimi's
# skills, whose server is the user's own entry (#3387).
_KOREAN_GUIDE_READMES = (
    "plugins/memtomem/README.md",
    "packages/memtomem-claude-plugin/README.md",
    "packages/opencode-memtomem/README.md",
    "packages/memtomem-antigravity-plugin/README.md",
    "packages/memtomem-cursor-plugin/README.md",
    "packages/memtomem-openclaw-bundle/README.md",
    "packages/memtomem-kimi-skills/README.md",
    "packages/memtomem-hermes-plugin/README.md",
)


def _extra_closure(extras: list[str]) -> set[str]:
    """*extras*, every memtomem extra they pull in, and the distributions they name."""
    with (_REPO_ROOT / "packages/memtomem/pyproject.toml").open("rb") as handle:
        optional = tomllib.load(handle)["project"]["optional-dependencies"]
    seen: set[str] = set()
    pending = list(extras)
    while pending:
        extra = pending.pop()
        if extra in seen:
            continue
        seen.add(extra)
        for requirement in optional[extra]:
            nested = re.match(r"memtomem\[([^\]]+)\]", requirement)
            if nested:
                pending.extend(name.strip() for name in nested.group(1).split(","))
            else:
                seen.add(re.split(r"[\s<>=!~;\[]", requirement, maxsplit=1)[0].lower())
    return seen


def _repo_path_of_link(readme: Path, target: str) -> Path | None:
    """The repository file a README link names, or ``None`` for an outside URL."""
    if target.startswith(_GITHUB_BLOB_PREFIX):
        return (_REPO_ROOT / target[len(_GITHUB_BLOB_PREFIX) :]).resolve()
    if "://" in target or not target:
        return None
    return (readme.parent / unquote(target)).resolve()


class TestKoreanKeywordSearchGuide:
    """The plugin-side Korean tokenizer guide and the surfaces that point at it (#3387)."""

    @pytest.mark.parametrize("readme", _KOREAN_GUIDE_READMES)
    def test_each_plugin_readme_links_the_guide(self, readme: str) -> None:
        path = _REPO_ROOT / readme
        # Absolute: each README is also read from a copy outside the repository (a plugin
        # cache, an npm package, a copied plugin directory), where a relative link breaks.
        targets = {
            t for t in _markdown_link_targets(_read(path)) if t.startswith(_GITHUB_BLOB_PREFIX)
        }
        resolved = {_repo_path_of_link(path, t) for t in targets}
        assert _KOREAN_GUIDE.resolve() in resolved, f"{readme} does not link {_KOREAN_GUIDE.name}"

    def test_every_plugin_launch_in_the_contract_still_lacks_the_korean_extra(self) -> None:
        # The guide's premise. Once the launchers carry ``korean``, the guide and its
        # pointers describe a problem that no longer exists and should go.
        with (_REPO_ROOT / "packages/memtomem-plugin-assets/contract.toml").open("rb") as f:
            extras = tomllib.load(f)["core"]["mcp_extras"]
        assert extras
        closure = _extra_closure(extras)
        assert "korean" not in closure
        assert "kiwipiepy" not in closure

    def test_the_all_extra_still_includes_korean(self) -> None:
        # The guide tells a Kimi Code user that a ``memtomem[all]`` launch needs nothing more.
        closure = _extra_closure(["all"])
        assert "korean" in closure
        assert "kiwipiepy" in closure

    def test_the_rebuild_steps_match_the_status_warning(self) -> None:
        from memtomem.server.tools.status_config import _tokenizer_fallback_warning

        storage = types.SimpleNamespace(fts_tokenizer_effective="unicode61")
        fix = _tokenizer_fallback_warning("kiwipiepy", storage)["fix"]
        fix_spans = re.findall(r"`([^`]+)`", fix)
        guide_spans = re.findall(r"`([^`]+)`", _read(_KOREAN_GUIDE))
        rebuild = [s for s in fix_spans if s.startswith("mem_do(")]
        reply = [s for s in fix_spans if s.startswith("FTS index rebuilt with")]
        cli = [s for s in fix_spans if s.startswith("mm config set")]
        assert len(rebuild) == len(reply) == len(cli) == 1, fix_spans
        for span in (*rebuild, *reply, *cli):
            assert span in guide_spans, f"the guide does not state {span!r} as the warning does"

    @staticmethod
    def _contract_extras() -> list[str]:
        with (_REPO_ROOT / "packages/memtomem-plugin-assets/contract.toml").open("rb") as f:
            return list(tomllib.load(f)["core"]["mcp_extras"])

    @staticmethod
    def _guide_spans() -> list[str]:
        return re.findall(r"`([^`]+)`", _read(_KOREAN_GUIDE))

    @staticmethod
    def _host_rows() -> dict[str, str]:
        text = _read(_KOREAN_GUIDE)
        header = "| Host | Keeping one server, the Korean one |"
        rows = text.split(header, 1)[1].split("\n\n", 1)[0].strip().splitlines()[1:]
        return {row.split("|")[1].strip(): row for row in rows}

    def test_the_guide_states_the_launch_change_from_the_contract(self) -> None:
        extras = self._contract_extras()
        spans = self._guide_spans()
        assert f"memtomem[{','.join(extras)}]==<version>" in spans
        assert f"memtomem[{','.join([*extras, 'korean'])}]==<version>" in spans

    def test_the_claude_registration_is_the_plugin_launch_with_korean(self) -> None:
        plugin = json.loads(_read(_REPO_ROOT / "packages/memtomem-claude-plugin/.mcp.json"))
        server = plugin["mcpServers"]["memtomem"]
        commands = [s for s in self._guide_spans() if s.startswith("claude mcp add")]
        assert len(commands) == 1, commands
        argv = shlex.split(commands[0])
        split = argv.index("--")
        options, launch = argv[:split], argv[split + 1 :]
        assert options[:6] == ["claude", "mcp", "add", "-s", "user", "memtomem"]
        env_args = options[6:]
        assert env_args[::2] == ["-e"] * (len(env_args) // 2)
        env = dict(value.split("=", 1) for value in env_args[1::2])
        assert env == server["env"]
        extras = self._contract_extras()
        plain = re.compile(rf"memtomem\[{re.escape(','.join(extras))}\]==[^\s]+")
        korean = f"memtomem[{','.join([*extras, 'korean'])}]==<version>"
        expected = [
            server["command"],
            *(korean if plain.fullmatch(a) else a for a in server["args"]),
        ]
        assert launch == expected

    def test_the_openclaw_entry_is_the_bundle_launch_with_korean(self) -> None:
        # Measured on OpenClaw 2026.12.14 (#4085): an ``mcp.servers`` entry replaces the
        # bundle's server only under the bundle's server name, so the guide's entry must be
        # the bundle launch with ``korean`` added and nothing else changed.
        bundle = json.loads(_read(_REPO_ROOT / "packages/memtomem-openclaw-bundle/.mcp.json"))
        assert list(bundle["mcpServers"]) == ["memtomem"]
        server = bundle["mcpServers"]["memtomem"]
        commands = [s for s in self._guide_spans() if s.startswith("openclaw mcp set")]
        assert len(commands) == 1, commands
        argv = shlex.split(commands[0])
        assert len(argv) == 5, argv
        assert argv[:4] == ["openclaw", "mcp", "set", "memtomem"]
        extras = self._contract_extras()
        plain = re.compile(rf"memtomem\[{re.escape(','.join(extras))}\]==[^\s]+")
        assert sum(1 for a in server["args"] if plain.fullmatch(a)) == 1, server["args"]
        korean = f"memtomem[{','.join([*extras, 'korean'])}]==<version>"
        expected = {
            **server,
            "args": [korean if plain.fullmatch(a) else a for a in server["args"]],
        }
        assert json.loads(argv[4]) == expected

    def test_the_repair_checks_both_warnings_before_the_rebuild(self) -> None:
        text = _read(_KOREAN_GUIDE)
        repair = text.split("## Repair the index", 1)[1]
        rebuild = repair.index("`mem_do(")
        for warning in ("`tokenizer_fallback`", "`tokenizer_switch_pending`"):
            assert -1 < repair.find(warning) < rebuild, (
                f"{warning} is not checked before the rebuild"
            )
        assert -1 < repair.find("`search.tokenizer` set to `kiwipiepy`") < rebuild

    def test_the_hermes_readme_counts_a_pending_switch_to_kiwi_as_affected(self) -> None:
        from memtomem.server.tools.status_config import _tokenizer_warning

        storage = types.SimpleNamespace(
            fts_tokenizer="unicode61", fts_tokenizer_effective="unicode61"
        )
        warning = _tokenizer_warning("kiwipiepy", storage)
        assert warning is not None and warning["kind"] == "tokenizer_switch_pending"
        text = _read(_REPO_ROOT / "packages/memtomem-hermes-plugin/README.md")
        section = text.split("## Korean keyword search\n", 1)[1].split("\n## ", 1)[0]
        check = " ".join(
            section.split("Ask Hermes for memtomem status", 1)[1].split("\n\n")[0].split()
        )
        assert (
            "When it shows `search.tokenizer` as `kiwipiepy`, either of these warnings means "
            "this server is affected: `tokenizer_fallback` or `tokenizer_switch_pending`."
        ) in check
        # The README may describe the warning only by what its detail says on such a store.
        state = "backend is still set to"
        assert state in warning["detail"] and state in check
        for absent in ("fallen back", "cannot be found"):
            assert absent not in warning["detail"]
            assert absent not in check

    def test_the_reconcile_rows_name_real_doctor_choices(self) -> None:
        rows = self._host_rows()
        doctor = _CLI.commands["doctor"]
        choices = {
            p.name: set(p.type.choices) for p in doctor.params if isinstance(p.type, click.Choice)
        }
        assert "`mm doctor --mcp-client claude --reconcile keep-manual`" in rows["Claude Code"]
        assert "`mm doctor --mcp-client agy --reconcile keep-manual`" in rows["Antigravity CLI"]
        assert "`mm doctor --mcp-client codex`" in rows["Codex CLI"]
        assert "`[mcp_servers.memtomem]`" in rows["Codex CLI"]
        assert {"claude", "agy", "codex"} <= choices["mcp_client"]
        assert "keep-manual" in choices["reconcile"]

    def test_the_host_table_names_every_host_once(self) -> None:
        text = _read(_KOREAN_GUIDE)
        header = "| Host | Keeping one server, the Korean one |"
        assert text.count(header) == 1
        rows = text.split(header, 1)[1].split("\n\n", 1)[0].strip().splitlines()[1:]
        hosts = [row.split("|")[1].strip() for row in rows]
        assert hosts == [
            "Claude Code",
            "Codex CLI",
            "Antigravity CLI",
            "OpenCode",
            "Cursor",
            "Kimi Code",
            "OpenClaw",
            "Hermes Agent",
        ]

    def test_the_guide_links_resolve_to_files_and_anchors(self) -> None:
        text = _read(_KOREAN_GUIDE)
        raw = [t.strip().strip("<>") for t in _LINK.findall(text)]
        local = [t for t in raw if "://" not in t]
        assert local, "the guide lost its links"
        for target in local:
            file_part, _, anchor = target.partition("#")
            path = (_KOREAN_GUIDE.parent / unquote(file_part)).resolve()
            assert path.exists(), f"the guide links a missing file: {target}"
            if anchor:
                assert anchor in _anchors(_read(path)), (
                    f"the guide links a missing anchor: {target}"
                )

    def test_getting_started_points_korean_preset_users_at_the_guide(self) -> None:
        targets = _markdown_link_targets(_read(_GUIDES / "getting-started.md"))
        assert "korean-keyword-search.md" in targets


class TestCodexQuickstartCoexistenceAndServerIdentity:
    """Step 4 in both quickstarts runs the Codex coexistence check after install
    and before a new thread, and tells how to identify which server answered (#3529)."""

    _LOCALES = (
        (_PLUGIN_QUICKSTART, "## 4. Path B: install the Codex CLI plugin"),
        (_VIBE_GUIDE, "## 4. 경로 B: Codex CLI 플러그인 설치"),
    )

    @pytest.mark.parametrize(("path", "heading"), _LOCALES, ids=[p.name for p, _ in _LOCALES])
    def test_step_4_checks_coexistence_before_new_thread_and_identifies_server(
        self, path: Path, heading: str
    ) -> None:
        version = _plugin_contract()["core"]["version"]
        pinned_doctor = (
            f"uvx --python 3.12 --from 'memtomem=={version}' mm doctor --mcp-client codex"
        )
        manifest = json.loads(_read(_REPO_ROOT / "plugins/memtomem/.mcp.json"))
        server = manifest["mcpServers"]["memtomem"]
        expected_launch = f"{server['command']} {' '.join(server['args'])}"

        section = _heading_section(_read(path), heading)
        commands = _fenced_commands(section)
        assert pinned_doctor in commands
        assert commands.index("codex plugin add memtomem@memtomem") < commands.index(pinned_doctor)
        assert commands.index(pinned_doctor) < commands.index("codex")
        assert "`mm doctor --mcp-client codex`" in section
        assert "mcp-clients.md#keep-manual-mcp-and-plugin-skills" in section
        assert section.index("mm doctor --mcp-client codex") < section.index(
            "$memtomem:memtomem-status"
        )

        flat = " ".join(section.split())
        for marker in (
            "`mcp__<server>__mem_status`",
            "`/mcp`",
            "`codex mcp list`",
            "`[mcp_servers.memtomem]`",
            f"`{expected_launch}`",
        ):
            assert marker in flat, f"{path.name} step 4 lost {marker!r}"


class TestPrefixIndexNoticeDocs:
    """What the guides say about ``keyword_index_no_prefix_index`` (#4428)."""

    def test_the_notice_points_at_a_heading_that_exists(self) -> None:
        import asyncio

        from memtomem.server.tools import status_config

        storage = types.SimpleNamespace(keyword_index_is_legacy=lambda: _async_true())
        warning = asyncio.run(
            status_config._prefix_index_warning(
                storage, status_config._PREFIX_INDEX_NOTICE_MIN_CHUNKS
            )
        )
        assert warning is not None
        path, anchor = warning["doc"].split("#")
        assert path == "docs/guides/configuration.md"
        heading = "### Prefix index of the keyword table"
        assert anchor == heading.removeprefix("### ").lower().replace(" ", "-")
        assert f"\n{heading}\n" in _read(_CONFIGURATION_GUIDE)

    def test_the_guides_give_the_threshold_the_code_uses(self) -> None:
        from memtomem.server.tools.status_config import _PREFIX_INDEX_NOTICE_MIN_CHUNKS

        written = f"{_PREFIX_INDEX_NOTICE_MIN_CHUNKS:,} chunks or more"
        section = _read(_CONFIGURATION_GUIDE).split("### Prefix index of the keyword table\n", 1)[1]
        section = " ".join(section.split("\n## ", 1)[0].split())
        assert (
            f"reports `keyword_index_no_prefix_index` for such a store once it holds {written}"
            in section
        )
        reference = _read(_GUIDES / "reference" / "data-config-cli.md")
        assert f"`keyword_index_no_prefix_index` (a store of {written}" in reference
        assert f"`keyword_index_no_prefix_index` for a store of {written}" in " ".join(
            _read(_REPO_ROOT / "CHANGELOG.md").split()
        )


def test_the_tokenizer_mismatch_points_at_a_heading_that_exists() -> None:
    from memtomem.server.tools import status_config

    storage = types.SimpleNamespace(fts_tokenizer_effective="unicode61")
    warning = status_config._keyword_index_tokenizer_warning(
        "unicode61", storage, frozenset({"kiwipiepy"})
    )
    assert warning is not None
    assert warning["doc"] == "docs/guides/configuration.md#rebuild-the-keyword-index"
    section = _read(_CONFIGURATION_GUIDE).split("\n### Rebuild the keyword index\n", 1)[1]
    assert f"`{warning['kind']}`" in section.split("\n## ", 1)[0]


async def _async_true() -> bool:
    return True


# ── ``mm context sync`` examples name the kinds they push (#4499) ─────────────

# These options qualify an artifact push, and only ``--include`` selects one.
_SYNC_ARTIFACT_OPTIONS = {"--scope", "--label", "--runtime", "--force-unsafe"}


def _sync_examples_missing_include(text: str) -> list[str]:
    """Code units in Markdown *text* that run such a sync without ``--include``."""
    missing = []
    for _, unit in _markdown_code_units(text):
        for line in unit.splitlines():
            _, found, arguments = line.partition("context sync")
            options = {word.partition("=")[0] for word in arguments.split()}
            if found and options & _SYNC_ARTIFACT_OPTIONS and "--include" not in options:
                missing.append(line.strip())
    return missing


@pytest.mark.parametrize(
    ("text", "missing"),
    [
        ("run `mm context sync --scope user`", ["mm context sync --scope user"]),
        ("run `mm context\nsync --label v1`", ["mm context sync --label v1"]),
        (
            "```bash\nmm context sync --scope user\nmm context sync --include=agents\n```",
            ["mm context sync --scope user"],
        ),
        (
            "```bash\nmm context sync \\\n  --runtime claude\n```",
            ["mm context sync --runtime claude"],
        ),
        ("```bash\nmm context sync \\\n  --include=agents --scope user\n```", []),
        ("`mm context sync --scope user --include agents`", []),
        ("`mm context sync` without `--label`", []),
        ("```bash\nmm context sync --all-projects --yes\n```", []),
    ],
)
def test_sync_example_scan(text: str, missing: list[str]) -> None:
    assert [" ".join(line.split()) for line in _sync_examples_missing_include(text)] == missing


def test_sync_examples_with_artifact_options_name_the_kinds() -> None:
    """Without ``--include`` a sync pushes no artifact and regenerates CLAUDE.md etc."""
    found = {
        (path.relative_to(_REPO_ROOT).as_posix(), example)
        for path in _tracked_markdown()
        if path != _REPO_ROOT / "CHANGELOG.md"
        for example in _sync_examples_missing_include(_read(path))
    }
    # A table cell that names the option, not a command to run. Subtracted, not expected:
    # without Git metadata ``_tracked_markdown()`` leaves the ADRs out.
    found.discard(
        ("docs/adr/0011-canonical-artifact-scope-hierarchy.md", "mm context sync --scope=...")
    )
    assert not found
