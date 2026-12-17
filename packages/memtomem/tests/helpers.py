"""Shared test helpers for memtomem tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

import pytest

from memtomem.config import TargetScope
from memtomem.context._runtime_targets import runtime_fanout_root
from memtomem.context.migrate import _NON_SKILL_FANOUT_SUFFIX
from memtomem.context.scope_resolver import ArtifactKind
from memtomem.models import Chunk, ChunkMetadata
from memtomem.server.context import AppContext

# Slack allowed for assertions that pin a *remaining* share of a lock budget against
# its nominal ceiling. The shared-deadline pattern computes
# ``deadline = time.monotonic() + BUDGET`` and later ``deadline - time.monotonic()``;
# when both clock reads land in the same tick, ``fl(t0 + BUDGET) - t0`` exceeds
# ``BUDGET`` by up to half a ULP, so an exact ``<= BUDGET`` upper bound fails with
# values like ``30.000000000000227``. The excess is ULP-scale (~2e-13 s at these
# uptimes), which means the two reads returned the *same* value; Windows CI hits
# that far more often than Linux/macOS, so a Windows-only failure with this
# signature is arithmetic, not a platform bug and not a dependency change (#2073).
#
# 1e-6 is more than six orders of magnitude below the budgets in use, so a genuine overrun
# (``5.001``, ``30.5``) still fails the assertion. Import this constant rather than
# re-typing the literal: a future sweep for the vulnerable shape has to be able to
# find every site from one symbol.
BUDGET_TOLERANCE_S = 1e-6

# Developer ``MEMTOMEM_*`` env vars that would override an in-test config
# and break hermeticity. Add new top-level config sections here when they
# grow an env-var binding.
_MEMTOMEM_ENV_VARS = (
    "MEMTOMEM_EMBEDDING__PROVIDER",
    "MEMTOMEM_EMBEDDING__MODEL",
    "MEMTOMEM_EMBEDDING__DIMENSION",
    "MEMTOMEM_STORAGE__SQLITE_PATH",
    "MEMTOMEM_INDEXING__MEMORY_DIRS",
    "MEMTOMEM_SCHEDULER__ENABLED",
)


_WEB_STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "memtomem" / "web" / "static"

# #1517: context-gateway.js was split into ordered classic-script fragments.
# Whole-file readers (test_i18n, test_web_a11y, test_qa_audit_pins,
# test_web_mode) concatenate them in index.html LOAD ORDER via
# ``ctx_gateway_js_text()`` so a content assertion still sees the full module
# regardless of which fragment holds the line. This tuple MUST NOT be sorted:
# the ``_langchange_listener_body`` sentinel slice in test_i18n depends on the
# overview fragment (langchange #1 + the ``// Sync All button`` marker)
# preceding the conflict fragment (langchange #2), which alphabetical order
# would invert. Keep in sync with the ``<script>`` order in index.html and with
# ``CTX_GATEWAY_SCRIPTS`` in tests-js/setup/jsdom-app.mjs.
CTX_GATEWAY_JS_FILES = (
    "context-gateway-core.js",
    "context-gateway-controls.js",
    "context-gateway-overview.js",
    "context-gateway-list.js",
    "context-gateway-conflict.js",
    "context-gateway-detail.js",
    "context-gateway-actions.js",
    "context-gateway-pull.js",
    "context-gateway-global.js",
)


def ctx_gateway_js_text() -> str:
    """Concatenate the context-gateway.js fragment(s) in index.html load order."""
    return "\n".join(
        (_WEB_STATIC_DIR / name).read_text(encoding="utf-8") for name in CTX_GATEWAY_JS_FILES
    )


def consent_lines(caplog) -> list[str]:
    """ADR-0011 §5 Gate B consent lines captured so far (#2306).

    The audit line's whole value is that a confirmed ``project_shared``
    write leaves a record and an ordinary one leaves none, so surface
    tests assert on the *list*: one entry naming the surface on a
    confirmed run, and an empty list on a refused, dry-run, or
    other-tier run. Callers must wrap the exercise in
    ``caplog.at_level(logging.WARNING, logger="memtomem.privacy")``.
    """
    return [
        record.getMessage()
        for record in caplog.records
        if "project_shared.confirmed_via=" in record.getMessage()
    ]


# Where ``isolate_memtomem_env`` points ``config.d``: a child of this regular
# file, so it is never a directory and no fragment can be read from it.
_NO_CONFIG_D = Path(__file__).resolve() / "config.d"


def isolate_memtomem_env(monkeypatch) -> None:
    """Keep the developer's ``_MEMTOMEM_ENV_VARS``, ``config.json`` and ``config.d``
    away from a hand-built ``Mem2MemConfig`` passed to ``create_components``.

    The names in ``_MEMTOMEM_ENV_VARS`` are deleted, ``load_config_overrides`` is
    stubbed out, and ``config.d`` is pointed at a path that can never hold a
    fragment. Config loading and change detection (``load_config_d``,
    ``config_signature``) resolve the module's ``_CONFIG_D_PATH`` at call time,
    so ``create_components(config)`` with the default ``load_ambient_config=True``
    reads no fragment either (#3667). ``mm uninstall`` finds ``config.d`` through
    its own state directory and is not covered.

    A test that wants a live ``config.d`` calls ``isolate_config_paths`` after
    this helper. ``set_home`` after it does not bring ``config.d`` back.

    Used directly by tests that construct their own components (e.g. the
    LangGraph adapter cases). The ``bm25_only_components`` fixture in
    ``conftest.py`` calls this internally for fixture-based callers.
    """
    for var in _MEMTOMEM_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    import memtomem.config as _cfg

    monkeypatch.setattr(_cfg, "load_config_overrides", lambda c: None)
    monkeypatch.setattr(_cfg, "_CONFIG_D_PATH", _NO_CONFIG_D)


def set_home(monkeypatch: pytest.MonkeyPatch, path: Path | str) -> None:
    """Override the home directory for tests that exercise ``Path.home()``
    or ``Path("~/...").expanduser()``.

    On POSIX, ``Path.home()`` reads ``HOME``. On Windows it reads
    ``USERPROFILE`` first (then ``HOMEDRIVE``+``HOMEPATH``), so a bare
    ``monkeypatch.setenv("HOME", ...)`` is silently ignored on Windows
    runners and tests end up reading/writing the real user home. Setting
    both env vars is harmless on POSIX (stdlib ignores ``USERPROFILE``)
    and correct on Windows.
    """
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))


def write_new_revision(path: Path, text: str) -> None:
    """Write ``text`` and leave ``path`` with a later mtime than it had before.

    Config reloads compare mtimes, so two revisions with the same mtime look
    like one. Raising the mtime after a write is not enough: two writes in one
    clock tick start from the same value and end at the same value (#4190). The
    mtime before the write is therefore part of the comparison.
    """
    previous_ns = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(text, encoding="utf-8")
    newer_ns = max(previous_ns, path.stat().st_mtime_ns) + 1_000_000
    os.utime(path, ns=(newer_ns, newer_ns))


def init_git_repo(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """``git init`` *root* with Git's ambient state out of the way.

    The user's and the system's Git config are replaced by empty files, the variables that
    name a repository (``GIT_DIR`` and friends), inject configuration (``GIT_CONFIG_COUNT``,
    ``GIT_CONFIG_PARAMETERS``) or name a template directory are removed, the repository
    is made without a template, and its own ``core.excludesFile`` is the null device, so
    Git's default user ignore file (``$XDG_CONFIG_HOME/git/ignore``, ``~/.config/git/ignore``)
    is not read either. Nothing outside the test shapes what Git says about the repository at
    *root*. A test of an inherited variable sets it after this call. Skips when Git is not
    installed.
    """
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_TEMPLATE_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "--template=", str(root)], check=True, timeout=60)
    subprocess.run(
        ["git", "-C", str(root), "config", "core.excludesFile", os.devnull],
        check=True,
        timeout=60,
    )


def _settings_env_config() -> tuple[str, str]:
    """``(env_prefix, env_nested_delimiter)`` as ``Mem2MemConfig`` declares them.

    Read off ``model_config`` rather than retyped: these two strings decide what
    the scrub below considers config, so a change to either has to move the
    scrub with it. ``test_ambient_env_hermeticity`` pins the values, so a change
    is loud rather than silent.
    """
    from memtomem.config import Mem2MemConfig

    settings = Mem2MemConfig.model_config
    return settings["env_prefix"].upper(), settings["env_nested_delimiter"]


#: Everything ``Mem2MemConfig`` binds from the environment lives under this
#: prefix; the delimiter is what separates a *section* from a *field* in a
#: binding — ``MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE``.
MEMTOMEM_ENV_PREFIX, MEMTOMEM_ENV_NESTED_DELIMITER = _settings_env_config()


def memtomem_config_section_names() -> frozenset[str]:
    """Top-level ``Mem2MemConfig`` section names, uppercased.

    Read off the model rather than written down, so a new section is covered
    the day it lands.
    """
    from memtomem.config import Mem2MemConfig

    return frozenset(name.upper() for name in Mem2MemConfig.model_fields)


def ambient_memtomem_config_env(environ: Mapping[str, str]) -> list[str]:
    """Names in ``environ`` that bind config, in either of the two shapes.

    The prefix alone is *not* the config surface, so it cannot be the boundary:
    this package also reads flat ``MEMTOMEM_*`` switches straight from the
    environment — ``MEMTOMEM_UPDATE_WIRE_GOLDENS`` (documented as the way to
    regenerate the wire goldens), ``MEMTOMEM_TOOL_MODE``,
    ``MEMTOMEM_LOG_LEVEL``, ``MEMTOMEM_WIKI_PATH``, ``MEMTOMEM_FASTEMBED_CACHE``,
    ``MEMTOMEM_INDEX_DEBOUNCE_QUEUE``, ``MEMTOMEM_TEST_*``. A developer exports
    those to steer the run they are starting; scrubbing them silently disables
    the workflow they asked for.

    pydantic-settings binds a nested model from the environment two ways, and
    both are here:

    * ``MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE`` — one field, found by the
      ``env_nested_delimiter``.
    * ``MEMTOMEM_EMBEDDING='{"onnx_batch_size": 7}'`` — the whole section as
      JSON, a *flat* name. It reaches the running config whether or not
      ``config.json`` claims the field: ``env_var_owning`` recognises both
      spellings since issue #2390, so a redirected config layer is no defence
      against either. The developer's shell is deciding, which is what the
      scrub is for. Both outcomes are pinned in
      ``test_ambient_env_hermeticity``.

    The second shape is why this function has to know the section names: no
    lexical rule separates ``MEMTOMEM_EMBEDDING`` from ``MEMTOMEM_TOOL_MODE``.
    Prefix, delimiter and section names are all read off ``Mem2MemConfig``, so
    a new config field or section is covered without anyone updating a list,
    and a new flat switch is spared without anyone adding an exemption — as
    long as the model keeps the shape those three readings assume. A top-level
    validation alias would bind a name outside the prefix, and a section that
    is itself a ``BaseSettings`` would read its own environment; neither is
    visible in the parent's ``model_fields``, and
    ``test_ambient_env_hermeticity`` fails loudly if either appears.

    Matching is case-insensitive because pydantic-settings binds env names
    case-insensitively — a lowercase ``memtomem_embedding__onnx_batch_size``
    owns the field just as well.
    """
    sections = memtomem_config_section_names()
    selected = []
    for key in environ:
        upper = key.upper()
        if not upper.startswith(MEMTOMEM_ENV_PREFIX):
            continue
        rest = upper[len(MEMTOMEM_ENV_PREFIX) :]
        if MEMTOMEM_ENV_NESTED_DELIMITER in rest or rest in sections:
            selected.append(key)
    return selected


def isolate_config_paths(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    """Point the ``~/.memtomem`` config layer at ``root`` and return it.

    ``config.json`` *and* the ``config.d`` directory: they are separate module
    constants and every reader — :func:`memtomem.config.load_config_overrides`,
    :func:`memtomem.config.load_config_d`,
    :func:`memtomem.config_signature.current_signature` — resolves them
    independently, so redirecting one still leaves the other pointing at the
    developer's real home.

    For a test that only needs the real home kept out of reach, this is the
    narrower alternative to :func:`set_home`: it moves nothing but the config
    layer. A test whose subject *is* ``Path.home()`` still wants ``set_home``.

    Give ``root`` a directory of its own — ``tmp_path_factory.mktemp()`` — and
    not the test's own ``tmp_path``: a test that asserts its ``tmp_path`` came
    out empty (``TestChunkCrudCrossProcessLock`` in ``test_web_routes.py``)
    counts a config home dropped there as a stray artifact of the route.
    """
    import memtomem.config as _config_module

    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(_config_module, "_CONFIG_OVERRIDE_PATH", root / "config.json")
    monkeypatch.setattr(_config_module, "_CONFIG_D_PATH", root / "config.d")
    return root


#: Written to stdout by every poisoned click prompt entry point. Any test that
#: pins a ``--json`` stdout payload fails on its own assertions if this leaks.
CLICK_PROMPT_SENTINEL = "<click-prompt-machinery-entered>"


def poison_click_prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make click's prompt machinery loud and stdout-polluting.

    ``cli._prompts.confirm(err=True)`` promises it never enters click's prompt
    machinery — that promise is what keeps ``--json`` stdout a single JSON
    document (#1640). The original pins simulated the hazard by forcing click's
    Windows prompt branch with ``monkeypatch.setattr(click.termui, "WIN", True)``;
    click 8.5 deleted that branch (``termui`` no longer imports ``WIN`` and
    ``_readline_prompt`` has no platform fork), so the pins raised
    ``AttributeError``. Poisoning the machinery pins the same promise without
    depending on a platform branch that may not exist.

    Returns a list that records the name of every prompt entry point reached,
    so a caller asserts ``calls == []``. Each entry point also writes
    :data:`CLICK_PROMPT_SENTINEL` to stdout, which independently breaks the
    caller's ``json.loads(result.stdout)``.

    Patched:

    * ``click.confirm`` / ``click.prompt`` — the package attributes
      ``_prompts`` actually resolves at call time.
    * ``click.termui._readline_prompt`` — the chokepoint both ``termui.confirm``
      and ``termui.prompt`` route through on click 8.4 *and* 8.5, covering the
      callers that bypass the package alias (option prompting, click core's own
      aliases, a direct ``click.termui.confirm``). It is a private name, but
      ``monkeypatch.setattr`` defaults to ``raising=True``, so a rename in a
      future click fails these tests loudly instead of silently disarming them.

    ``termui.visible_prompt_func`` is deliberately *not* patched: these pins run
    under ``CliRunner``, whose ``isolation()`` reassigns it inside ``invoke``
    and restores it afterwards, so a poison installed there is overwritten
    before the command runs — armed-looking and dead.
    """
    import click
    import click.termui

    calls: list[str] = []

    def _poison(name: str):
        def _fire(*args, **kwargs):
            calls.append(name)
            sys.stdout.write(CLICK_PROMPT_SENTINEL)
            return False if name == "click.confirm" else ""

        return _fire

    monkeypatch.setattr(click, "confirm", _poison("click.confirm"))
    monkeypatch.setattr(click, "prompt", _poison("click.prompt"))
    monkeypatch.setattr(click.termui, "_readline_prompt", _poison("click.termui._readline_prompt"))
    return calls


def session_span(session_id: str | None = None):
    """Stand-in for ``_provenance.untracked_write`` that yields ``session_id``.

    For tests that drive an untracked-mutation tool against a stub app with no
    session state: the span registers nothing and flags nothing.
    """
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def span(app, *, admit: bool = True):
        yield session_id if admit else None

    return span


class StubCtx:
    """Minimal stand-in for MCP ``Context`` so MCP tools can be invoked
    directly from tests without a live FastMCP session.
    """

    def __init__(self, app: AppContext) -> None:
        class _RC:
            pass

        self.request_context = _RC()
        self.request_context.lifespan_context = app


def seed_multi_runtime(
    project_root: Path,
    kind: ArtifactKind,
    name: str,
    per_runtime: dict[str, str],
    *,
    scope: TargetScope = "project_shared",
) -> dict[str, Path]:
    """Seed the same artifact ``name`` into several runtime dirs with divergent bytes.

    Resolves each runtime directory through :func:`runtime_fanout_root` so the
    fixture can never drift from ``RUNTIME_FANOUT_TABLE`` — a runtime whose
    fan-out is ``None`` for this (kind, scope) is skipped. ``per_runtime`` maps
    a runtime label (``"claude"``, ``"gemini"``, ``"codex"``, ``"kimi"``) to the
    body that runtime's copy should carry.

    The on-disk filename matches what each runtime actually uses so a seeded
    fixture is one the extract engines would really read (else the test could
    false-green): skills land as ``<name>/SKILL.md`` (tree layout); every other
    kind uses :data:`memtomem.context.migrate._NON_SKILL_FANOUT_SUFFIX` — the
    same per-(kind, runtime) suffix table the fan-out / cleanup paths use, so
    e.g. codex agents are ``.toml`` and kimi agents ``.yaml``, not ``.md``. An
    unmapped (kind, runtime) raises rather than silently writing a file the
    engine will ignore.

    Returns the map of runtime label → the file that was written, for assertion.
    """
    written: dict[str, Path] = {}
    for runtime, body in per_runtime.items():
        runtime_dir = runtime_fanout_root(kind, runtime, scope, project_root)
        if runtime_dir is None:
            continue
        if kind == "skills":
            dest = runtime_dir / name / "SKILL.md"
        else:
            try:
                suffix = _NON_SKILL_FANOUT_SUFFIX[kind][runtime]
            except KeyError as exc:
                raise ValueError(
                    f"seed_multi_runtime: no filename convention for ({kind}, {runtime})"
                ) from exc
            dest = runtime_dir / f"{name}{suffix}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")
        written[runtime] = dest
    return written


def make_chunk(
    content: str = "test content",
    tags: tuple[str, ...] = (),
    namespace: str = "default",
    source: str = "test.md",
    heading: tuple[str, ...] = (),
    embedding: list[float] | None = None,
    origin: str | None = None,
) -> Chunk:
    """Create a test Chunk with sensible defaults."""
    return Chunk(
        content=content,
        metadata=ChunkMetadata(
            source_file=Path(f"/tmp/{source}"),
            tags=tuple(tags),
            namespace=namespace,
            heading_hierarchy=tuple(heading),
            origin=origin,
        ),
        # Batches commonly share namespace, source_file, and start_line, making
        # this the only varying UNIQUE-key column. Keep the full UUID (#2278).
        content_hash=f"hash-{uuid4().hex}",
        embedding=embedding if embedding is not None else [0.1] * 1024,
    )


def fake_context_windows(chunks: dict[Path, list[Chunk]] | list[Chunk]):
    """In-memory stand-in for ``StorageBackend.get_context_windows``.

    Takes either a ``{source_file: chunks}`` map or a flat list of one file's
    chunks (grouped by their own ``source_file``).

    Slices the physical order the caller hands it and counts with the real
    :func:`memtomem.search.visibility.neighbor_visible`, so a test that fakes
    storage still exercises the visibility rule rather than a second opinion
    about it. What it cannot certify is that the SQL says the same thing —
    ``test_context_window_storage.py`` runs both against one matrix for that.

    Mirrors the contract exactly: neighbours come back **unfiltered** (the
    caller screens them), and both counts **exclude the anchor**, which the
    caller adds back (#2236).

    It models no source holds, so ``hide_unavailable`` (#3114) changes nothing
    here. It is still required, as on the real method, so a caller that drops
    it fails against the fake too; it is not forwarded to ``neighbor_visible``,
    which does not take it.
    """
    from memtomem.search.visibility import neighbor_visible
    from memtomem.storage.base import ContextWindowRows

    if isinstance(chunks, dict):
        chunks_by_source = {Path(k): v for k, v in chunks.items()}
    else:
        chunks_by_source = {}
        for chunk in chunks:
            chunks_by_source.setdefault(Path(chunk.metadata.source_file), []).append(chunk)

    async def _get_context_windows(source_file, anchor_ids, window, *, hide_unavailable, **spec):
        assert isinstance(hide_unavailable, bool)
        chunks = chunks_by_source.get(Path(source_file), [])
        positions = {c.id: i for i, c in enumerate(chunks)}
        visible = [neighbor_visible(c, **spec) for c in chunks]
        out: dict = {}
        for anchor_id in anchor_ids:
            pos = positions.get(anchor_id)
            if pos is None:
                out[anchor_id] = None
                continue
            out[anchor_id] = ContextWindowRows(
                before=list(chunks[max(0, pos - window) : pos]) if window > 0 else [],
                after=list(chunks[pos + 1 : pos + 1 + window]) if window > 0 else [],
                visible_before=sum(1 for i in range(pos) if visible[i]),
                visible_total_excluding_anchor=sum(
                    1 for i, v in enumerate(visible) if v and i != pos
                ),
            )
        return out

    return _get_context_windows


# ``café`` in its two Unicode normalisation forms (#2544).
CAFE_NFC = "café"
CAFE_NFD = "café"


def filesystem_keeps_unicode_forms_apart(parent: Path) -> bool:
    """Whether ``parent``'s filesystem holds an NFC and an NFD name side by side.

    Asks the filesystem, never the code under test: a skip guard that consulted
    ``fold_path_form`` would turn a regression in it into a skip. ext4 and NTFS
    answer yes; APFS and HFS+ refuse the second ``mkdir``.
    """
    probe = parent / "unicode-form-probe"
    probe.mkdir()
    (probe / CAFE_NFC).mkdir()
    try:
        (probe / CAFE_NFD).mkdir()
    except FileExistsError:
        return False
    return True


def filesystem_folds_unicode_forms(parent: Path) -> bool:
    """Whether ``parent``'s filesystem finds an NFD name by its NFC spelling."""
    probe = parent / "unicode-fold-probe"
    probe.mkdir()
    (probe / CAFE_NFD).mkdir()
    return (probe / CAFE_NFC).exists()


def clean_preflight(*_args, **_kwargs):
    """A fake engine's ``preflight_mutation``: the file holds nothing flagged.

    The real method is synchronous; an ``AsyncMock`` attribute would hand the
    memory tools a coroutine, and a ``MagicMock`` a truthy ``rejection``.
    """
    from memtomem.indexing.engine import MutationPreflight

    return MutationPreflight(None, False, True)


def append_judged(
    file_path: Path,
    content: str,
    title: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """``memory_writer.append_entry`` for a test that only needs an entry in a file.

    The writer appends only to the file a preflight judged (#3289), so it takes
    the read as ``judged``; this reads the file right before the append, which
    is the judgement a test with nothing in between would get. Returns the
    text appended.
    """
    from memtomem.tools.memory_writer import append_entry, read_for_append

    return append_entry(file_path, content, title, tags, judged=read_for_append(file_path)).text


class LstatFaults:
    """Path-scoped ``lstat`` faults for the transfer identity cells (#3608).

    ``denied`` paths answer ``lstat`` with ``EACCES`` — the state of an entry
    whose parent lost search permission — and ``zeroed`` paths answer with
    ``st_ino == 0``, a filesystem that stopped reporting identity. Both sets are
    mutable, so a cell turns a fault on for one phase only.

    Patched at the two seams the engine reads, never ``os.lstat`` alone:
    ``Path.lstat`` is ``self.stat(follow_symlinks=False)`` on CPython 3.13, and
    Windows CPython can answer ``os.path.lexists`` natively, so one ``os.lstat``
    patch reaches neither everywhere. ``os.path.lexists`` answers ``False`` for
    a denied path, which is what it does for a real ``EACCES``. Injected rather
    than produced by ``chmod`` so the cells hold on Windows and as root.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import os

        self.denied: set[Path] = set()
        self.zeroed: set[Path] = set()
        real_lstat = Path.lstat
        real_lexists = os.path.lexists
        faults = self

        class _Zeroed:
            def __init__(self, info: os.stat_result) -> None:
                self._info = info

            def __getattr__(self, name: str) -> object:
                return getattr(self._info, name)

            st_ino = 0

        def lstat(path: Path, *args: object, **kwargs: object) -> object:
            if Path(path) in faults.denied:
                raise PermissionError(13, "Permission denied (injected)", str(path))
            info = real_lstat(path, *args, **kwargs)
            return _Zeroed(info) if Path(path) in faults.zeroed else info

        def lexists(path: object) -> bool:
            if isinstance(path, (str, os.PathLike)) and Path(path) in faults.denied:
                return False
            return real_lexists(path)

        monkeypatch.setattr(Path, "lstat", lstat)
        monkeypatch.setattr(os.path, "lexists", lexists)
