"""Shared fixtures for memtomem tests."""

from __future__ import annotations

import asyncio.events
import contextlib
import inspect
import os
import sys
from pathlib import Path
from typing import Iterator

# Ensure tests/ directory is importable for helpers.py
sys.path.insert(0, str(Path(__file__).parent))

import httpx
import pytest
import pytest_asyncio

from memtomem.config import Mem2MemConfig
from memtomem.server.component_factory import Components, create_components, close_components

# Re-export wiki fixtures so any test in this directory can request
# ``git_identity`` / ``wiki_root`` / ``unborn_wiki`` as a parameter without
# per-file imports. Keeping the definitions in ``_wiki_fixtures.py`` avoids
# bloating this already-heavy conftest with unrelated git-env plumbing.
from _wiki_fixtures import git_identity, unborn_wiki, wiki_root  # noqa: F401
from helpers import ambient_memtomem_config_env
import _home_guard as _home_guard
from _tmp_path_cleanup import pytest_runtest_makereport  # noqa: F401


# The Langfuse SDK's own env names. Sub-configs no longer bind bare env vars
# (#1522), but ``SessionTraceConfig``'s keys-required validator deliberately
# accepts LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY as SDK credentials — a
# developer shell or a sourced repo-root ``.env`` exporting them still defeats
# the keys-missing validator in any test that constructs the config (#1508).
_BARE_LANGFUSE_ENV_VARS = (
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LANGFUSE_HOST",
    "LANGFUSE_ENABLED",
)

# The documented nested surface for the same fields. Scrubbed by prefix, not a
# hand-list, so future SessionTraceConfig fields are covered automatically.
_SESSION_TRACE_ENV_PREFIX = "MEMTOMEM_SESSION_TRACE__"


#: Unattributed real-settings changes seen this session, rendered by
#: ``pytest_terminal_summary``.  A terminal-summary section rather than a
#: warning: it must stay visible under ``-p no:warnings`` and under any future
#: ``filterwarnings = error``, and it must not be able to fail a test.
_UNATTRIBUTED_HOME_CHANGES: list[tuple[str, _home_guard.Violation]] = []

#: Settings targets this session checks by write observation only, rendered by
#: ``pytest_terminal_summary`` for the same reasons as the list above.
_DEGRADED_HOME_TARGETS: list[_home_guard.DegradedTarget] = []


class _HomeGuardSession:
    """Session-scoped state for the real-settings tripwire.

    ``targets`` are fingerprinted around every test.  ``degraded`` targets
    could not be fingerprinted when the session armed, and are checked only
    by the witness.  The witness is built from both, so it exists even when
    every target is degraded.
    """

    def __init__(
        self,
        mode: _home_guard.GuardMode,
        targets: tuple[Path, ...],
        degraded: tuple[_home_guard.DegradedTarget, ...],
    ) -> None:
        self.mode = mode
        self.targets = targets
        self.degraded = degraded
        watched = targets + tuple(Path(alias) for item in degraded for alias in item.aliases)
        self.witness = _home_guard.WriteWitness(watched) if watched else None


@pytest.fixture(scope="session")
def _real_home_guard_targets() -> tuple[tuple[Path, ...], tuple[_home_guard.DegradedTarget, ...]]:
    """Capture the real user-settings targets before tests can redirect HOME."""
    if not _home_guard.guard_enabled():
        return (), ()
    targets = _home_guard.derive_targets(Path.home())
    watched, degraded = _home_guard.partition_baseline(
        targets, _home_guard.snapshot_files(targets), _home_guard.guard_mode()
    )
    _DEGRADED_HOME_TARGETS.extend(degraded)
    return watched, degraded


@pytest.fixture(scope="session")
def _real_home_guard_session(
    _real_home_guard_targets: tuple[tuple[Path, ...], tuple[_home_guard.DegradedTarget, ...]],
) -> _HomeGuardSession:
    """Arm the in-process write witness once for the whole session.

    ``sys.addaudithook`` cannot be removed, so the hook is installed at most
    once per pytest process and stays inert while no window is open.
    """
    targets, degraded = _real_home_guard_targets
    session = _HomeGuardSession(_home_guard.guard_mode(), targets, degraded)
    if session.witness is not None:
        session.witness.install()
    return session


@pytest.fixture(autouse=True)
def _real_home_write_guard(
    request: pytest.FixtureRequest,
    _real_home_guard_session: _HomeGuardSession,
) -> Iterator[None]:
    """Fail the test that leaves a real runtime settings file changed.

    Autouse function fixtures are established before ordinary function
    fixtures and torn down after them, so this brackets their writes as well as
    the test body.  The target tuple is session-scoped and lexical: a test's
    later ``set_home`` call cannot redirect the guard away from the real files.

    A net change is only charged to this test when the witness saw this process
    write that path (#2355).  A change nobody here was seen making is recorded
    for the session summary, and fails only in strict mode.  Strict mode also
    fails a test the witness saw attempt to open one of these files for
    writing, or to rename, remove or truncate it, even when its bytes are
    unchanged at teardown (#2302): a write restored before the test ended
    passes the digest check.
    """
    guard = _real_home_guard_session
    witness = guard.witness
    if witness is None:
        yield
        return

    nodeid = request.node.nodeid
    before = _home_guard.snapshot_files(guard.targets)
    _home_guard.require_armable(before)
    witness.begin_window(nodeid)
    yield
    after = _home_guard.snapshot_files(guard.targets)
    observations = witness.drain()
    violations = _home_guard.diff_files(before, after)
    attributed, unattributed = _home_guard.classify(violations, observations)
    attributed += _home_guard.degraded_writes(guard.degraded, observations)
    if attributed:
        pytest.fail(
            _home_guard.format_violations(nodeid, attributed, observations),
            pytrace=False,
        )
    if guard.mode == "strict":
        accesses = _home_guard.access_without_change(violations, observations, guard.degraded)
        if accesses:
            pytest.fail(
                _home_guard.format_access_without_change(nodeid, accesses),
                pytrace=False,
            )
    if unattributed:
        if guard.mode == "strict":
            pytest.fail(
                _home_guard.format_unattributed(nodeid, unattributed, guard.mode),
                pytrace=False,
            )
        _UNATTRIBUTED_HOME_CHANGES.extend((nodeid, item) for item in unattributed)


#: Header of the summary section.  Named so the wiring pins can assert on both
#: its presence and its absence.
HOME_GUARD_SUMMARY_HEADER = "home guard: unattributed real-settings change(s)"

#: Header of the degraded-target section, named for the same reason.
HOME_GUARD_DEGRADED_HEADER = "home guard: settings target(s) checked by write observation only"


def pytest_terminal_summary(terminalreporter) -> None:
    """Report what the real-settings guard could not fully watch this session."""
    _report_degraded_home_targets(terminalreporter)
    _report_unattributed_home_changes(terminalreporter)


def _report_degraded_home_targets(terminalreporter) -> None:
    if not _DEGRADED_HOME_TARGETS:
        return
    terminalreporter.write_sep("=", HOME_GUARD_DEGRADED_HEADER)
    for target in _DEGRADED_HOME_TARGETS:
        terminalreporter.write_line(f"  {target.path} — {target.reason}")
    terminalreporter.write_line(
        "  The guard does not read through these, so their content is not compared "
        "around each test. A test fails only when this process is seen writing the "
        "path or, for a symlink, the file it named at session start. A write from a "
        "subprocess, through mmap or a pre-opened descriptor, or under a dir_fd goes "
        f"unseen. Set {_home_guard.DISABLE_ENV}=strict to refuse to run instead, or "
        "point HOME and USERPROFILE at an empty directory to keep every target out "
        "of reach."
    )


def _report_unattributed_home_changes(terminalreporter) -> None:
    if not _UNATTRIBUTED_HOME_CHANGES:
        return
    terminalreporter.write_sep("=", HOME_GUARD_SUMMARY_HEADER)
    for nodeid, violation in _UNATTRIBUTED_HOME_CHANGES:
        terminalreporter.write_line(f"  {violation} — during {nodeid}")
    terminalreporter.write_line(
        "  No in-process write to these paths was observed, so no test is being "
        "blamed. Another owner of the file (an editor session) explains this; so "
        "does a write shape the witness cannot see. "
        f"Set {_home_guard.DISABLE_ENV}=strict to fail instead of reporting."
    )


# The root autouse fixtures below explicitly depend on
# ``_real_home_write_guard``.  That ordering makes the guard set up before the
# shared ``monkeypatch`` fixture and tear down after it, so a test that patches
# ``os.open``/``os.read`` cannot distort the real-settings comparison.


@pytest.fixture(scope="session", autouse=True)
def _scrub_ambient_memtomem_env() -> Iterator[None]:
    """Keep the developer's shell ``MEMTOMEM_*`` config env out of the session.

    ``Mem2MemConfig`` binds both shapes described below, and every loader
    yields to the environment: ``load_config_overrides`` skips a ``config.json``
    entry whose field an env var owns (``env_var_owning``). So a test can
    redirect the whole ``~/.memtomem`` config layer at a temp dir and still be
    handed the developer's value — ``MEMTOMEM_EMBEDDING__ONNX_BATCH_SIZE=4``
    reproduces #2386's failure with the file isolation fully in place. This
    repo's own ``scripts/setup-worktree.sh`` writes an ``.envrc`` exporting
    ``MEMTOMEM_*``, so the shell that this suite runs in is a realistic source.

    Session-scoped so it lands before any function fixture: the scrub must not
    undo a value a fixture set deliberately, and both
    ``_csrf_observe_only_default`` and the ``components`` fixture put
    ``MEMTOMEM_*`` names into the environment on purpose. A function-scoped
    prefix sweep would race them; a session-scoped one is guaranteed to run
    first and then leave them alone.

    What is scrubbed is the two shapes that bind config — a delimiter-bearing
    ``MEMTOMEM_<SECTION>__<FIELD>`` and a bare ``MEMTOMEM_<SECTION>`` carrying
    the section as JSON. The other flat ``MEMTOMEM_*`` names this package reads
    straight from the environment (``MEMTOMEM_UPDATE_WIRE_GOLDENS``,
    ``MEMTOMEM_TOOL_MODE``, ``MEMTOMEM_TEST_*`` and the rest) are a developer
    steering the run they are starting, and an earlier revision of this fixture
    scrubbed them — which silently disabled the documented golden-file
    regeneration workflow. See :func:`helpers.ambient_memtomem_config_env`.

    Anything read at import time, before this fixture is set up, is outside its
    reach — ``server/__init__.py`` captures ``MEMTOMEM_TOOL_MODE`` that early.
    """
    with pytest.MonkeyPatch.context() as mp:
        for key in ambient_memtomem_config_env(os.environ):
            mp.delenv(key, raising=False)
        yield


@pytest.fixture(autouse=True)
def _hermetic_dotenv(
    request: pytest.FixtureRequest,
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the developer's shell and repo-root ``.env`` out of every test.

    ``app_lifespan`` sources ``.env`` via ``_load_dotenv()``; python-dotenv
    resolves the file from the *calling frame's* location (walking up from
    ``server/lifespan.py`` to the repo root), so neither ``monkeypatch`` nor
    ``chdir`` contains it — one lifespan-driving test loads the developer's
    real credentials into ``os.environ`` for the rest of the pytest process
    (#1508). Tests that need the real loader opt out with
    ``@pytest.mark.real_dotenv``; the env scrub always applies.

    The scrub is case-insensitive (pydantic-settings binds env names
    case-insensitively, so lowercase ``langfuse_public_key`` leaks the same
    way) and also covers the documented ``MEMTOMEM_SESSION_TRACE__*`` surface
    a developer shell may export. Tests that need any of these set them via
    ``monkeypatch.setenv`` in their own body, which runs after this fixture.
    """
    for key in list(os.environ):
        upper = key.upper()
        if upper in _BARE_LANGFUSE_ENV_VARS or upper.startswith(_SESSION_TRACE_ENV_PREFIX):
            monkeypatch.delenv(key, raising=False)
    if request.node.get_closest_marker("real_dotenv") is None:
        from memtomem import _dotenv
        from memtomem.server import lifespan as lifespan_mod

        # Both: the lifespan's seam is what server code and existing tests
        # replace, the light module is what a caller outside the server
        # package reaches directly.
        monkeypatch.setattr(lifespan_mod, "_load_dotenv", lambda: None)
        monkeypatch.setattr(_dotenv, "load_dotenv", lambda: [])


def _ollama_available() -> bool:
    """Check if Ollama is reachable at localhost:11434."""
    try:
        r = httpx.get("http://localhost:11434/api/tags", timeout=2)
        return r.status_code == 200
    except Exception:
        return False


def _can_create_symlink() -> bool:
    """Probe whether the test runner can create filesystem symlinks.

    On Windows, ``os.symlink`` requires either Developer Mode or
    administrator privileges; without them every symlink-touching test
    raises ``OSError: [WinError 1314]`` ("client does not hold the
    required privilege"). CI is Linux-only, so this probe exists purely
    to keep the suite runnable for contributors on a locked-down Windows
    shell — they get a tidy SKIPPED row instead of a hard error in
    fixture setup.

    Both file *and* directory symlinks are probed: historically Windows
    treated them as separate privilege classes, and ``TestFsList.fs_tree``
    needs ``symlink_to(..., target_is_directory=True)`` specifically.
    Note: the probe runs in ``tempfile.gettempdir()``, which is what
    ``tmp_path`` defaults to — users who pass ``pytest --basetemp=...``
    pointed at a filesystem with different symlink semantics (e.g. FAT32,
    certain network mounts) may still see marked tests fail despite the
    probe passing.
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        # File-to-file symlink.
        file_target = Path(td) / "probe-file-target"
        file_link = Path(td) / "probe-file-link"
        file_target.touch()
        try:
            file_link.symlink_to(file_target)
        except (OSError, NotImplementedError):
            return False
        # Directory symlink — separate Windows privilege historically.
        dir_target = Path(td) / "probe-dir-target"
        dir_target.mkdir()
        try:
            (Path(td) / "probe-dir-link").symlink_to(dir_target, target_is_directory=True)
        except (OSError, NotImplementedError):
            return False
    return True


# Playwright's own default. The launch is a one-off per session, so the budget
# only matters when it is exceeded: a first launch on a cold CI runner missed the
# 2 s this used to allow and skipped the whole browser suite (#3453).
_PLAYWRIGHT_LAUNCH_TIMEOUT_MS = 30_000

# Set to ``1`` where the browser suite is the point of the run (the CI
# ``test-browser`` job): a failed probe is then a usage error, not 389 skips
# that pytest reports as a pass (#3453).
REQUIRE_BROWSER_ENV = "MEMTOMEM_TEST_REQUIRE_BROWSER"


def _playwright_browser_unavailable() -> str | None:
    """Return why ``@pytest.mark.browser`` tests cannot run, or ``None``.

    Two failure modes are folded together because the symptom — a
    ``@pytest.mark.browser`` test exploding in fixture setup — is the
    same: ``pytest-playwright`` not installed (most contributor
    laptops), or installed but ``playwright install chromium`` was
    never run (the binary download is ~150 MB and is opt-in for that
    reason). Either way, auto-skipping is the right behaviour.

    The probe imports the sync API and launches headless chromium. The
    reason names the exception (see ``_launch_error_summary``), so the skip
    reason and the required-browser error say what actually failed. The
    result is cached in
    ``_PLAYWRIGHT_UNAVAILABLE`` so the launch is paid once per session, not
    per item.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return f"pytest-playwright is not installed ({exc})"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, timeout=_PLAYWRIGHT_LAUNCH_TIMEOUT_MS)
            browser.close()
    except Exception as exc:
        return f"Chromium did not launch: {type(exc).__name__}: {_launch_error_summary(exc)}"
    return None


# Playwright frames its launch diagnostics in a box drawn with these characters.
_BOX_DRAWING = "\u2550\u2551\u2554\u2557\u255a\u255d"
_LAUNCH_ERROR_SUMMARY_CHARS = 400


def _launch_error_summary(exc: BaseException) -> str:
    """One line from a Playwright launch error, box drawing removed.

    The first line alone is not enough: a host missing system libraries gets
    ``BrowserType.launch: `` followed by a newline and the box that names the
    cause. So every non-empty line is kept, joined by spaces, and capped.
    """
    lines = (line.strip().strip(_BOX_DRAWING).strip() for line in str(exc).splitlines())
    summary = " ".join(line for line in lines if line)
    if len(summary) > _LAUNCH_ERROR_SUMMARY_CHARS:
        summary = summary[: _LAUNCH_ERROR_SUMMARY_CHARS - 1].rstrip() + "\u2026"
    return summary


def _browser_requirement_error(unavailable: str | None, required: str | None) -> str | None:
    """Return the usage error for a run that requires the browser suite, or ``None``.

    ``required`` is the raw ``MEMTOMEM_TEST_REQUIRE_BROWSER`` value. Only
    ``1`` and ``0`` (or unset/empty) are accepted: a value such as ``true``
    that silently meant "not required" would bring back the false green this
    switch exists to remove.
    """
    if required in (None, "", "0"):
        return None
    if required != "1":
        return f"{REQUIRE_BROWSER_ENV} must be 1 or 0, got {required!r}"
    if unavailable is None:
        return None
    return f"{REQUIRE_BROWSER_ENV}=1 but the browser tests cannot run: {unavailable}"


_OLLAMA_UP = _ollama_available()
_CAN_SYMLINK = _can_create_symlink()
_PLAYWRIGHT_UNAVAILABLE = _playwright_browser_unavailable()
# The opt-in ``hermes`` contract tests import the real Hermes modules from this checkout.
_HERMES_SRC_OK = (
    bool(os.environ.get("HERMES_SRC"))
    and (Path(os.environ.get("HERMES_SRC", "")) / "agent" / "memory_provider.py").is_file()
)


def pytest_collection_modifyitems(config, items):
    """Auto-skip tests whose marker prerequisites aren't met:

    - ``@pytest.mark.ollama`` when Ollama isn't reachable.
    - ``@pytest.mark.requires_symlinks`` when the filesystem can't make
      symlinks (Windows without Developer Mode / admin shell).
    - ``@pytest.mark.browser`` when ``pytest-playwright`` or Chromium
      isn't installed (the harness in ``tests/web/`` needs both) — unless
      ``MEMTOMEM_TEST_REQUIRE_BROWSER=1``, which makes that a usage error.
    - ``@pytest.mark.hermes`` when ``HERMES_SRC`` does not name a Hermes Agent
      checkout (one with ``agent/memory_provider.py``).
    """
    skip_ollama = pytest.mark.skip(reason="Ollama not running")
    skip_symlink = pytest.mark.skip(
        reason="Filesystem cannot create symlinks (Windows without Developer Mode/admin)"
    )
    browser_error = _browser_requirement_error(
        _PLAYWRIGHT_UNAVAILABLE, os.environ.get(REQUIRE_BROWSER_ENV)
    )
    if browser_error is not None:
        raise pytest.UsageError(browser_error)
    skip_browser = pytest.mark.skip(
        reason=f"{_PLAYWRIGHT_UNAVAILABLE} "
        "(install via `uv sync && uv run playwright install chromium`)"
    )
    skip_hermes = pytest.mark.skip(
        reason="HERMES_SRC does not name a Hermes Agent checkout (agent/memory_provider.py)"
    )
    for item in items:
        if not _OLLAMA_UP and "ollama" in item.keywords:
            item.add_marker(skip_ollama)
        if not _CAN_SYMLINK and "requires_symlinks" in item.keywords:
            item.add_marker(skip_symlink)
        if _PLAYWRIGHT_UNAVAILABLE is not None and "browser" in item.keywords:
            item.add_marker(skip_browser)
        if not _HERMES_SRC_OK and item.get_closest_marker("hermes") is not None:
            item.add_marker(skip_hermes)


_LEFTOVER_LOOP_HINT = (
    "an event loop is already registered as running on MainThread, so "
    "pytest-asyncio cannot start its runner. All this hook knows is that some "
    "loop is registered; the usual source is Playwright's sync API, whose "
    "dispatcher greenlet parks inside ``loop.run_until_complete`` for the whole "
    "session, and greenlets share the thread, so a browser spec earlier in the "
    "session leaves it behind (#2099). Check for one, and either run without "
    "browser specs in the same session or drive the coroutine on a worker "
    "thread the way tests/web/conftest.py's ``run_async`` fixture does."
)


def _drives_a_loop(func: object) -> bool:
    """Whether calling ``func`` needs an event loop on the calling thread.

    ``inspect.unwrap`` because pytest-asyncio's own ``pytest_fixture_setup`` is a
    hookwrapper: by the time a plain hook body runs it has already swapped an
    async fixture's ``func`` for a sync synchronizer, and only ``__wrapped__``
    still shows what the author declared.
    """

    original = inspect.unwrap(func) if func is not None else None
    return any(
        inspect.iscoroutinefunction(candidate) or inspect.isasyncgenfunction(candidate)
        for candidate in (func, original)
        if candidate is not None
    )


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Explain a leftover MainThread event loop before pytest-asyncio trips on it.

    Without this, the failure is a bare ``RuntimeError: Runner.run() cannot be
    called from a running event loop`` naming whichever test happens to run
    next, which reads as a bug in that test — #2099 cost a full investigation
    before the real cause was found.

    ``tests/web/conftest.py`` keeps that directory free of coroutine tests and
    async fixtures, which covers every CI invocation and the default full-suite
    order (``tests/web`` collects last, so nothing outside it runs afterwards).
    Hand-ordered paths can still reach the condition, so this says what happened
    rather than leaving the cryptic error.

    Diagnosis only: it fires solely on the condition that already breaks the
    test, so it never passes something that would otherwise fail.
    """

    if asyncio.events._get_running_loop() is None:
        return
    if not pytest_asyncio.is_async_test(item) and not _drives_a_loop(getattr(item, "obj", None)):
        return
    pytest.fail(f"{item.nodeid} is a coroutine test and {_LEFTOVER_LOOP_HINT}", pytrace=False)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_fixture_setup(fixturedef, request):
    """Same diagnosis for the async-fixture path.

    A sync test body is no proof of safety: pytest-asyncio drives async fixtures
    through the same runner, and sync tests do request them here (``components``
    below is an async generator fixture). Covers dynamic
    ``request.getfixturevalue`` requests too, since this runs whenever pytest
    actually resolves the fixture.

    An outer wrapper rather than a plain hook so the diagnosis lands *before*
    pytest-asyncio's own wrapper allocates its scoped runner: cleaning that
    runner up under the parked loop adds a second, misleading RuntimeWarning
    that pytest-asyncio says will become an error.
    """

    if asyncio.events._get_running_loop() is not None and _drives_a_loop(
        getattr(fixturedef, "func", None)
    ):
        pytest.fail(
            f"fixture {fixturedef.argname!r} is async and {_LEFTOVER_LOOP_HINT}",
            pytrace=False,
        )
    return (yield)


@pytest.fixture(autouse=True)
def _local_model_available(
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``mm init`` / ``mm setup`` find the local model usable, without asking.

    The real check downloads the model or asks the model host for it, so an
    init test would depend on the network. A subprocess still runs it.
    """
    monkeypatch.setattr("memtomem.cli._model_check.local_model_problem", lambda *_a, **_k: None)


@pytest.fixture(autouse=True)
def _no_real_agent_cli(_real_home_write_guard: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Connecting an agent never runs the ``claude`` or ``codex`` on this machine.

    Their plugin commands clone a repository and edit the agent's settings.
    """
    from memtomem.cli import _agent_connect

    monkeypatch.setattr(
        _agent_connect,
        "_run",
        lambda argv, **_k: _agent_connect._Ran(False, f"{argv[0]} is not run in tests"),
    )


@pytest.fixture(autouse=True)
def _fresh_remote_inference_announcements():
    """Each test starts with no remote endpoint announced yet.

    ``announce_remote_endpoint`` warns once per endpoint per process; without
    this, whichever test first builds a remote client would silence the
    warning for every later test that asserts on it.
    """
    from memtomem import inference_endpoints

    previous = inference_endpoints._reset_announced_for_tests()
    yield
    inference_endpoints._restore_announced_for_tests(previous)


@pytest.fixture(autouse=True)
def _isolated_runtime_dir(
    tmp_path,
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Keep all runtime coordination, including subprocesses, per-test."""
    target = tmp_path / "mm-runtime"
    monkeypatch.setenv("_MEMTOMEM_TEST_RUNTIME_DIR", str(target))
    return target


@pytest.fixture(autouse=True)
def _isolated_instance_registry(
    tmp_path,
    _isolated_runtime_dir: Path,
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
):
    """Point the instance registry (#1935) at a per-test directory suite-wide.

    The registry lives under the stable ``_runtime_paths.runtime_dir()``.
    Without isolation, any test that drives
    ``collect_status_report`` against a real DB file, or a lifespan test
    that reaches ``ensure_initialized``, would probe (and its stale-GC
    would *mutate*) the real registry — including a genuinely live
    server's sentinels on a dev machine. Patching the two path resolvers
    inside ``_instance_registry`` redirects every consumer (status seam,
    uninstall probe, registration) because they all share these module
    globals. Module state (active dict, procid) is swapped per test so a
    registration leaked by one test can never make ``mm uninstall``
    tests see a phantom LIVE server. Tests that need the registry
    anchored elsewhere (uninstall staging) re-patch the same attributes,
    which overrides this default cleanly.
    """
    import memtomem._instance_registry as _reg

    rt = _isolated_runtime_dir

    def _rt():
        return rt

    def _ensure_rt():
        rt.mkdir(mode=0o700, exist_ok=True)
        return rt

    active: dict = {}
    presence: dict = {}
    barriers: set = set()
    monkeypatch.setattr(_reg, "runtime_dir", _rt)
    monkeypatch.setattr(_reg, "ensure_runtime_dir", _ensure_rt)
    monkeypatch.setattr(_reg, "_active", active)
    # The startup presence population (#2230) is a second dict and needs the
    # same per-test swap: a marker leaked by one test would otherwise still be
    # published when the next one reads the registry.
    monkeypatch.setattr(_reg, "_active_presence", presence)
    monkeypatch.setattr(_reg, "_active_barriers", barriers)
    monkeypatch.setattr(_reg, "_procid", None)
    yield
    # Release any registration a test made and forgot to clean — leaked
    # flock handles would otherwise pile up for the pytest process
    # lifetime and the shared atexit handler would walk a stale dict.
    for inst in [*active.values(), *presence.values()]:
        inst.cleanup()
    # Same for lifecycle barriers (#1936). NOTE this sweep is a *safety
    # net, not a verification tool*: because it silently releases a leaked
    # hold at teardown, no test may infer "the code released the barrier"
    # from a later test passing. Tests that assert a release path must
    # re-acquire within the same test, before this runs.
    for barrier in list(barriers):
        barrier.release()


@pytest.fixture(autouse=True)
def _csrf_observe_only_default(
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default CSRF enforcement to OFF for the test suite.

    Production defaults to enforce. Most route tests build TestClients
    via ``create_app`` and exercise route logic, not the middleware —
    threading the per-process token + a loopback Host/Origin into every
    request would be churn for zero security value. The middleware is
    exhaustively tested in ``tests/test_web_csrf_middleware.py``.

    Tests that need to exercise the production posture either build their
    own FastAPI app and flip ``app.state.csrf_enforce = True``, or use
    ``monkeypatch.setenv("MEMTOMEM_WEB__CSRF_ENFORCE", ...)`` directly —
    both override this autouse default cleanly.
    """
    monkeypatch.setenv("MEMTOMEM_WEB__CSRF_ENFORCE", "0")


@pytest.fixture(autouse=True)
def _isolate_claude_projects_scan(
    tmp_path,
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point the ``~/.claude/projects`` scan at a nonexistent dir suite-wide.

    ``auto_display_configured_projects`` is on by default in production, so
    ``discover_project_scopes`` now scans ``~/.claude/projects/`` (filtered to
    roots with a runtime marker) unless gated. Without this isolation any test
    that lists project scopes — directly or via a route — would pick up the
    developer's real Claude project history and break exact-count assertions.
    ``_CLAUDE_PROJECTS_DIR`` is captured at import time, so sandboxing HOME does
    not cover it; we patch the module attribute directly. Tests that exercise
    the scan monkeypatch ``_CLAUDE_PROJECTS_DIR`` themselves, which overrides
    this default cleanly (and reverts in LIFO order at teardown).
    """
    import memtomem.context.projects as _proj

    monkeypatch.setattr(_proj, "_CLAUDE_PROJECTS_DIR", tmp_path / "no-claude-projects")


@pytest.fixture(autouse=True)
def _uv_workspace_root_is_the_directory(
    _real_home_write_guard: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Answer ``uv workspace dir`` as uv does for a project in no workspace:
    the directory itself.

    ``mm init`` / ``mm uninstall`` ask the host's ``uv`` which environment a
    source/project install uses. Unstubbed, every test that builds a
    ``RuntimeProfile`` would depend on whether uv is installed, its version,
    and whether it accepts the fixture's ``pyproject.toml`` (a manifest
    without ``version`` is an error there). Tests of workspace membership or
    of uv failing replace this with their own answer; the real-uv tests in
    ``test_init_cmd.py`` call the function captured at import.

    ``UV_PROJECT_ENVIRONMENT`` from the developer's shell would move the
    environment those profiles name, and ``UV_NO_PROJECT`` / ``UV_ISOLATED``
    make the real function answer unknown; tests that exercise them set them.
    ``UV_NO_GROUP`` naming ``dev`` adds a clause to a source checkout's sync
    hint (#3820), which many tests pin without it.
    """
    for name in ("UV_PROJECT_ENVIRONMENT", "UV_NO_PROJECT", "UV_ISOLATED", "UV_NO_GROUP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        "memtomem.cli.init_cmd._uv_workspace_root",
        lambda directory: (directory, None),
    )


@pytest.fixture
def cwd_outside_checkout(tmp_path_factory, monkeypatch):
    """Run the test from a scratch directory under pytest's temporary base (#4102).

    Bundle import judges each ``source_file`` with the indexer's exclude rules.
    Without ``path_base``, a bare name such as ``notes.md`` resolves against the
    cwd, and with no memory dir configured the nested-worktree rule bounds it by
    the enclosing repository: run from ``<repo>/.claude/worktrees/<name>``,
    every bare name was excluded. Modules whose records use bare names opt in
    through ``pytestmark``. This holds only while the temporary base itself is
    outside a nested worktree.
    """
    monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))


@pytest.fixture
def folds_unicode_forms(monkeypatch):
    """Key paths as macOS does: NFC and NFD spellings fold to one (#235).

    ``fold_path_form`` folds only on macOS, where the filesystem treats the two
    forms as one path (#2544). Tests that pin the folding contract force it on
    so they run on every CI platform, not only the macOS job.
    """
    import memtomem.storage.sqlite_helpers as _helpers

    monkeypatch.setattr(_helpers, "FOLDS_UNICODE_FORMS", True)


@pytest.fixture
async def components(tmp_path, monkeypatch):
    """Create components with a temporary DB for isolated testing."""
    import json

    db_path = str(tmp_path / "test.db")
    mem_dir = str(tmp_path / "memories")
    # exist_ok: pytest reuses tmp_path roots; on Windows a previous session's
    # SQLite/ONNX handle leak can leave this dir behind and trip WinError 183.
    # See #206.
    (tmp_path / "memories").mkdir(exist_ok=True)

    monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", db_path)
    monkeypatch.setenv("MEMTOMEM_INDEXING__MEMORY_DIRS", json.dumps([mem_dir]))
    monkeypatch.setenv("MEMTOMEM_EMBEDDING__MODEL", "bge-m3")
    monkeypatch.setenv("MEMTOMEM_EMBEDDING__DIMENSION", "1024")

    config = Mem2MemConfig()
    config.storage.sqlite_path = Path(db_path)
    config.embedding.model = "bge-m3"
    config.embedding.dimension = 1024
    config.indexing.memory_dirs = [Path(mem_dir)]

    # load_ambient_config=False: neither ~/.memtomem/config.d nor config.json is
    # layered onto this config (the config.d half is pinned by
    # test_component_fixture_hermeticity.py).
    comp = await create_components(config, load_ambient_config=False)
    yield comp
    await close_components(comp)


@pytest.fixture
def storage(components: Components):
    return components.storage


@pytest.fixture
def pipeline(components: Components):
    return components.search_pipeline


@pytest.fixture
def engine(components: Components):
    return components.index_engine


@pytest.fixture
def memory_dir(components: Components):
    return Path(components.config.indexing.memory_dirs[0]).expanduser().resolve()


@pytest.fixture
async def bm25_only_components(tmp_path, monkeypatch):
    """Real BM25-only component stack with a tmp DB + memory_dir.

    Hermetic against ``~/.memtomem/config.json``, ``~/.memtomem/config.d``
    (pinned by ``test_component_fixture_hermeticity.py``) and the environment
    variables that bind ``Mem2MemConfig``. Dense search is off so we don't pull an
    embedder; ``chunks_vec`` still needs a non-zero dimension to satisfy
    ``upsert_chunks``. Yields ``(components, memory_dir)``.

    Shared between MCP-tool integration tests that need real storage but
    no embedding model — see ``test_multi_agent_integration.py`` and
    ``test_batch_add_tag_isolation.py``.
    """
    db_path = tmp_path / "bm25.db"
    mem_dir = tmp_path / "memories"
    # exist_ok: see ``components`` fixture above — Windows tmp_path reuse. #206.
    mem_dir.mkdir(exist_ok=True)

    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)

    config = Mem2MemConfig()
    config.storage.sqlite_path = db_path
    config.indexing.memory_dirs = [mem_dir]
    config.embedding.dimension = 1024
    config.search.enable_dense = False  # BM25-only — no embedder needed

    comp = await create_components(config, load_ambient_config=False)
    try:
        yield comp, mem_dir
    finally:
        await close_components(comp)


@pytest.fixture
async def onnx_components(tmp_path, monkeypatch):
    """Component stack with ONNX multilingual MiniLM-L12 against a tmp DB.

    Hermetic against ``~/.memtomem/config.json``, ``~/.memtomem/config.d`` and
    the environment variables that bind ``Mem2MemConfig``.

    Used by ``test_golden_path.py``, which expects the fastembed model to be
    cached by the ``test-golden-path`` CI job, and by
    ``test_component_fixture_hermeticity.py``, which checks its config without
    loading the model.
    Determinism env vars (``PYTHONHASHSEED``, ``OMP_NUM_THREADS``) are set at
    the CI job level; this fixture does not re-set them in-process.
    """
    db_path = tmp_path / "golden.db"
    mem_dir = tmp_path / "memories"
    # exist_ok: see ``components`` fixture above — Windows tmp_path reuse. #206.
    mem_dir.mkdir(exist_ok=True)

    for var in (
        "MEMTOMEM_EMBEDDING__PROVIDER",
        "MEMTOMEM_EMBEDDING__MODEL",
        "MEMTOMEM_EMBEDDING__DIMENSION",
        "MEMTOMEM_STORAGE__SQLITE_PATH",
        "MEMTOMEM_INDEXING__MEMORY_DIRS",
    ):
        monkeypatch.delenv(var, raising=False)

    config = Mem2MemConfig()
    config.storage.sqlite_path = db_path
    config.indexing.memory_dirs = [mem_dir]
    config.embedding.provider = "onnx"
    config.embedding.model = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    config.embedding.dimension = 384
    # Keep the real FastEmbed golden path below the model's native 128-token
    # limit so the test proves memtomem actively narrows the tokenizer.
    config.embedding.max_sequence_tokens = 64

    comp = await create_components(config, load_ambient_config=False)
    try:
        yield comp, mem_dir
    finally:
        await close_components(comp)


_FASTEMBED_CACHE_ENV = ("MEMTOMEM_FASTEMBED_CACHE", "FASTEMBED_CACHE_PATH")


def _verified_cached_e5_tokenizer() -> str | None:
    """A copy of the pinned tokenizer already in a fastembed cache, read only.

    Looks where the product would (the non-empty overrides, then the default
    ``~/.memtomem/cache/fastembed``) without creating or writing anything, and
    returns a file only when its checksum is the pinned one.
    """
    import hashlib
    from pathlib import Path

    from memtomem.embedding.profiles import E5_MODEL, E5_REVISION, E5_TOKENIZER_SHA256

    roots = [os.environ[name] for name in _FASTEMBED_CACHE_ENV if os.environ.get(name)]
    roots.append(str(Path.home() / ".memtomem" / "cache" / "fastembed"))
    snapshot = Path("models--" + E5_MODEL.replace("/", "--"), "snapshots", E5_REVISION)
    for root in roots:
        candidate = Path(root).expanduser() / snapshot / "tokenizer.json"
        if not candidate.is_file():
            continue
        with candidate.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == E5_TOKENIZER_SHA256:
                return str(candidate)
    return None


@pytest.fixture(scope="session")
def _e5_tokenizer_file(tmp_path_factory) -> str:
    """The pinned E5 ``tokenizer.json``, checksum-verified, as a plain path.

    Reuses a verified copy from an existing cache without writing to it;
    otherwise downloads into a temporary cache, never the developer's. Skips
    only when the file cannot be fetched. A checksum mismatch on the download
    (``ValueError``) is a real failure and propagates.
    """
    pytest.importorskip("tokenizers")
    pytest.importorskip("huggingface_hub")
    httpx = pytest.importorskip("httpx")
    from huggingface_hub.errors import HfHubHTTPError, LocalEntryNotFoundError

    from memtomem.embedding.profiles import E5_TOKENIZER, resolve_tokenizer

    cached = _verified_cached_e5_tokenizer()
    if cached is not None:
        return cached
    with pytest.MonkeyPatch.context() as mp:
        # ``MEMTOMEM_FASTEMBED_CACHE`` outranks ``FASTEMBED_CACHE_PATH``, so
        # this alone keeps the download out of any cache the developer uses.
        mp.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path_factory.mktemp("fastembed")))
        try:
            path = resolve_tokenizer(E5_TOKENIZER)
        except (HfHubHTTPError, LocalEntryNotFoundError, OSError, httpx.TransportError) as exc:
            pytest.skip(f"pinned E5 tokenizer unavailable: {type(exc).__name__}: {exc}")
    return str(path)


@pytest.fixture
def accept_any_recorded_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a test stop a made-up pid: the process-generation gate accepts any pid (#3490).

    Stop paths signal a pid only while the OS reports the start token its pid file
    recorded. Tests that exercise the stop machinery with invented pids and payloads
    without a token opt in with ``pytestmark = pytest.mark.usefixtures(...)``; the gate
    itself is tested against real processes in ``test_signal_generation_gate.py`` and
    ``test_process_birth.py``, which never use this.
    """
    from memtomem import _process_birth

    class _Accepted:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def still_recorded(self) -> bool:
            return True

        def send_signal(self, sig: int) -> None:
            os.kill(self.pid, sig)

    @contextlib.contextmanager
    def accept(pid, _birth):
        yield _Accepted(pid) if pid is not None else None

    monkeypatch.setattr(_process_birth, "is_recorded_process", lambda pid, _birth: pid is not None)
    monkeypatch.setattr(_process_birth, "pinned_process", accept)
