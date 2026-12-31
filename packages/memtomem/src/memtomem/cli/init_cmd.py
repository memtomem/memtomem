"""memtomem init — interactive setup wizard."""

from __future__ import annotations

import copy
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn

import click

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig

from memtomem.cli._index_progress import (
    _collect_seed_scale as _collect_seed_scale,
)
from memtomem.cli._index_progress import (
    print_blocked_summary,
    print_exempted_summary,
    print_index_errors,
)
from memtomem.cli._index_progress import (
    run_with_progress as _run_index_with_progress,
)
from memtomem._claude_plugin_contract import LAUNCH_ENV
from memtomem._runtime_paths import _hint_quote, scrub_text
from memtomem.cli.init_presets import PRESETS, _VALID_PRESETS, get_preset
from memtomem.config import EmbeddingConfig, validate_default_namespace_write
from memtomem.secret_masking import mask_secrets, shown_name
from memtomem.cli.wizard import (
    StepRetry,
    WizardCancel,
    fail_step,
    nav_confirm,
    nav_prompt,
    run_steps,
    silent_step,
    step_header,
)

InstallType = Literal["source", "project", "tool", "uvx"]
CwdInstallType = Literal["source", "project", "pypi"]
MmBinaryOrigin = Literal["uv-tool", "uvx", "venv-relative", "system", "unknown"]


def _run(cmd: list[str], timeout: int = 30, output: bool = True) -> subprocess.CompletedProcess:
    """Run a command and return the result."""
    if not output:
        return subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout
        )
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _isatty() -> bool:
    """Module-level indirection for ``sys.stdin.isatty()``.

    Exists so tests can patch the default-interactive TTY gate without
    fighting CliRunner's substituted ``sys.stdin`` (see
    ``feedback_clirunner_isatty_seam.md``). Since #1631 the shared
    non-TTY gate in :func:`init` routes through this for *every*
    interactive branch — the preset picker, ``--preset <name>`` and
    ``--advanced`` — so patching it here decides all three. The other
    legacy ``sys.stdin.isatty()`` call sites in this module each have
    their own test paths.
    """
    return sys.stdin.isatty()


def _ollama_available() -> bool:
    return shutil.which("ollama") is not None


def _claude_cli_found() -> bool:
    return shutil.which("claude") is not None


def _ollama_running() -> bool:
    try:
        if sys.platform == "win32":
            output = False
        else:
            output = True
        return _run(["ollama", "list"], timeout=5, output=output).returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _ollama_has_model(model: str) -> bool | None:
    """Tri-state: True/False/None.

    ``None`` = couldn't reach the Ollama server (timeout, non-zero exit,
    binary missing). The caller must distinguish this from ``False``
    (server reachable, model not installed) — silently treating ``None``
    as ``False`` was the original #626 bug, where a server timeout was
    misread as "model absent" and the wizard offered a doomed
    ``ollama pull`` instead of surfacing the real error.
    """
    try:
        result = _run(["ollama", "list"], timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return model in result.stdout


def _test_openai_key(api_key: str) -> bool:
    try:
        import httpx

        resp = httpx.post(
            "https://api.openai.com/v1/embeddings",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"input": "test", "model": "text-embedding-3-small"},
            timeout=10.0,
        )
        return resp.status_code == 200
    except Exception:
        return False


def _detect_source_install() -> Path | None:
    """Walk up at most 5 ancestors (cwd included) looking for a memtomem
    source workspace (:func:`_is_memtomem_workspace`). Returns its root, or
    ``None`` if there is none. Other workspaces on the way are walked past."""
    check = Path.cwd()
    for _ in range(5):
        if _is_memtomem_workspace(check):
            return check
        check = check.parent
    return None


# Flags for :func:`_load_pyproject`'s open. Windows has no ``O_NONBLOCK`` or
# ``O_NOCTTY`` (and no FIFOs) and opens in text mode unless ``O_BINARY`` is given.
_PYPROJECT_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_NOCTTY", 0)
    | getattr(os, "O_BINARY", 0)
)


def _load_pyproject(pyproject: Path) -> dict | None:
    """Parse *pyproject*, or ``None`` when it is missing, not a regular file
    (opening a FIFO would block), unreadable (including a ``PermissionError``
    on a symlink whose target the user cannot access, which ``Path.exists()``
    and ``Path.is_file()`` raise on Python 3.12 and 3.13 — measured on 3.12.12
    and 3.13.9; 3.14.7 answers ``False``), not valid UTF-8
    (``tomllib`` raises ``UnicodeDecodeError`` for that, not
    ``TOMLDecodeError``) or not valid TOML. Callers pass the path without an
    ``exists()`` check of their own.

    ``is_file()`` keeps anything else from being opened at all; the open does
    not block and the descriptor is checked again, so a file swapped for a
    FIFO after that check is refused rather than waited on (#3526)."""
    try:
        if not pyproject.is_file():
            return None
        fd = os.open(pyproject, _PYPROJECT_OPEN_FLAGS)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with open(fd, "rb", closefd=False) as fh:
            return tomllib.load(fh)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    finally:
        os.close(fd)


def _uv_table(data: dict) -> dict:
    tool = data.get("tool")
    uv_section = tool.get("uv") if isinstance(tool, dict) else None
    return uv_section if isinstance(uv_section, dict) else {}


def _is_memtomem_workspace(root: Path) -> bool:
    """True iff ``root/pyproject.toml`` is a uv workspace whose root installs
    memtomem from a workspace member — where the source-checkout commands
    (``uv run --directory <root> memtomem-server``, ``uv sync --dev``) work.

    All three must hold:

    - a ``[tool.uv.workspace]`` table;
    - a ``[tool.uv.sources]`` entry for ``memtomem`` with ``workspace = true``;
    - memtomem in ``[project] dependencies``, the ``dev`` dependency group or
      ``[tool.uv] dev-dependencies`` — the ones a default or ``--dev`` sync
      installs. An optional extra or another group does not count.

    Member globs are not expanded: uv itself rejects a ``workspace = true``
    source that names no member, and a member the root depends on without
    that source."""
    data = _load_pyproject(root / "pyproject.toml")
    if data is None:
        return False
    uv_section = _uv_table(data)
    if not isinstance(uv_section.get("workspace"), dict):
        return False
    sources = uv_section.get("sources")
    if not isinstance(sources, dict) or not any(
        _canonical_pkg_name(name) == "memtomem"
        and isinstance(spec, dict)
        and spec.get("workspace") is True
        for name, spec in sources.items()
    ):
        return False
    project = data.get("project")
    groups = data.get("dependency-groups")
    return (
        (isinstance(project, dict) and _list_has_memtomem(project.get("dependencies")))
        or (isinstance(groups, dict) and _list_has_memtomem(groups.get("dev")))
        or _list_has_memtomem(uv_section.get("dev-dependencies"))
    )


# PEP 508 dependency-spec leading name (``re.match`` against the trimmed
# string). Group 1 captures the bare name before any extras / specifiers /
# markers. Used by :func:`_list_has_memtomem`.
_PEP508_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
# The name, then the bracketed extras if any (group 2). Used by
# :func:`_workspace_requests_extras`.
_PEP508_EXTRAS_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")


def _canonical_pkg_name(name: str) -> str:
    """PEP 503 normalized name: lowercase + collapse ``-_.`` runs to ``-``.

    Used for dependency-name comparison so ``Memtomem`` and ``MEMTOMEM``
    match ``memtomem`` (``mem_tomem`` becomes ``mem-tomem``, another name).
    Inlined instead of pulling in ``packaging.utils.canonicalize_name``
    because the rule is one regex and ``packaging`` isn't a runtime dep of
    the wizard."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _list_has_memtomem(deps: object) -> bool:
    """True iff *deps* is a list of PEP 508 strings, one of which names memtomem."""
    if not isinstance(deps, list):
        return False
    for entry in deps:
        if not isinstance(entry, str):
            continue
        match = _PEP508_NAME_RE.match(entry.strip())
        if match and _canonical_pkg_name(match.group(1)) == "memtomem":
            return True
    return False


def _workspace_requests_extras(root: Path, extras: list[str]) -> bool | None:
    """Whether the memtomem requirements *root* lists for ``uv sync --dev`` request
    every one of *extras*; ``None`` when ``root/pyproject.toml`` cannot be read.

    Reads the three lists :func:`_is_memtomem_workspace` accepts — ``[project]
    dependencies``, the ``dev`` group and ``[tool.uv] dev-dependencies`` — and
    takes the union of the extras their memtomem entries request; ``all``
    covers every extra. Only certain evidence counts: an entry with an
    environment marker, a group the ``dev`` group includes and a default group
    are left out, because whether the sync selects them depends on the platform
    and on uv's settings. ``False`` therefore means "not shown", which the
    recovery words as a condition, not as a missing extra (#3526).

    ``True`` is about the manifest, not the sync: the ``dev`` group's entries are
    installed only when the sync selects that group, which ``UV_NO_GROUP`` naming
    it prevents (see :func:`_uv_no_group_names_dev`)."""
    data = _load_pyproject(root / "pyproject.toml")
    if data is None:
        return None
    project = data.get("project")
    groups = data.get("dependency-groups")
    lists = (
        project.get("dependencies") if isinstance(project, dict) else None,
        groups.get("dev") if isinstance(groups, dict) else None,
        _uv_table(data).get("dev-dependencies"),
    )
    requested: set[str] = set()
    for deps in lists:
        if not isinstance(deps, list):
            continue
        for entry in deps:
            if not isinstance(entry, str) or ";" in entry:
                continue
            match = _PEP508_EXTRAS_RE.match(entry.strip())
            if not match or _canonical_pkg_name(match.group(1)) != "memtomem":
                continue
            for extra in (match.group(2) or "").split(","):
                if extra.strip():
                    requested.add(_canonical_pkg_name(extra.strip()))
    if "all" in requested:
        return True
    return all(_canonical_pkg_name(extra) in requested for extra in extras)


def _uv_no_group_names_dev() -> bool:
    """True iff ``UV_NO_GROUP`` in this environment names the ``dev`` group: the
    value is split on whitespace and each name compared through
    :func:`_canonical_pkg_name`. ``UV_NO_GROUP`` naming ``dev`` keeps
    ``uv sync --dev`` from installing that group (#3820)."""
    names = os.environ.get("UV_NO_GROUP", "").split()
    return any(_canonical_pkg_name(name) == "dev" for name in names)


def _workspace_extras_condition(root: Path) -> str:
    """The requirement a source checkout's ``uv sync --dev`` must select, for
    :func:`_extra_install_hint` and the missing-``.venv`` line."""
    pyproject = scrub_text(str(root / "pyproject.toml"))
    return f"a memtomem requirement in {pyproject} that uv sync --dev installs on this platform"


def _pyproject_depends_on_memtomem(pyproject: Path) -> bool:
    """True iff ``pyproject.toml`` declares ``memtomem`` as a dependency.

    Checks PEP 621 ``[project] dependencies`` and ``[project] optional-
    dependencies``, PEP 735 ``[dependency-groups]``, and the legacy
    ``[tool.uv] dev-dependencies`` (predates PEP 735; older ``uv`` setups
    that haven't migrated still use it). Names are normalized per PEP 503
    before comparison so ``memtomem[all]>=0.1``, ``Memtomem``, and
    ``memtomem @ git+…`` all match.

    Returns ``False`` when :func:`_load_pyproject` cannot parse the file —
    classification falls through to ``pypi`` in that case, which is the
    safe default (the PyPI / uv-tool install hint always works; the
    workspace ``uv sync`` hint requires a parseable workspace).

    Without the check, any ancestor ``pyproject.toml`` would count as a
    project that depends on memtomem: running ``mm init`` inside another
    Python repo would probe that repo's ``.venv`` for memtomem's extras and
    tell it to edit a requirement it does not have."""
    data = _load_pyproject(pyproject)
    if data is None:
        return False

    project = data.get("project")
    if isinstance(project, dict):
        if _list_has_memtomem(project.get("dependencies")):
            return True
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for deps in optional.values():
                if _list_has_memtomem(deps):
                    return True
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for deps in groups.values():
            if _list_has_memtomem(deps):
                return True
    return _list_has_memtomem(_uv_table(data).get("dev-dependencies"))


def _detect_project_install() -> Path | None:
    """Walk up at most 5 ancestors (cwd included) looking for a
    ``pyproject.toml`` that depends on memtomem
    (:func:`_pyproject_depends_on_memtomem`). Returns its directory or
    ``None``. Ancestors that do not depend on memtomem are walked past, so a
    nested foreign pyproject does not shadow an outer dependent one.

    Pair with :func:`_detect_source_install` and check it first: memtomem's
    own workspace root (its ``dev`` group) and its LangChain member both
    depend on memtomem, so this walk alone would call the checkout a
    project."""
    check = Path.cwd()
    for _ in range(5):
        if _pyproject_depends_on_memtomem(check / "pyproject.toml"):
            return check
        check = check.parent
    return None


def _detect_mm_binary_origin(
    interpreter: Path, *, runtime_matches_workspace: bool
) -> MmBinaryOrigin:
    """Classify how the current ``mm`` interpreter was installed/invoked.

    - ``venv-relative`` — interpreter lives under the workspace ``.venv/``.
      Caller passes ``runtime_matches_workspace`` because that comparison
      needs the workspace root, which lives in :class:`RuntimeProfile`.
    - ``uvx`` — ephemeral environment cached under ``uv/archive-v*`` or
      ``uv/builds-v*`` (uvx-managed cache dirs).
    - ``uv-tool`` — installed via ``uv tool install``; venv lives under
      ``uv/tools/<name>/`` in uv's data dir.
    - ``system`` — interpreter is a well-known system Python location
      (``/usr/bin``, ``/usr/local/bin``, ``/opt/homebrew/bin``, ``/bin``).
    - ``unknown`` — anything else. Conservative default; the wizard treats
      this like ``uv-tool`` in branching for now (most non-uvx, non-system
      installs ARE ``uv tool install``).

    Path-segment matching uses :attr:`Path.parts` so the logic is OS-neutral
    (avoids ``/`` vs ``\\`` slash assumptions for the rare case someone runs
    on Windows). Heuristic, not authoritative — wrong answers degrade to the
    legacy ``uv-tool`` branch via the default mapping in the caller."""
    if runtime_matches_workspace:
        return "venv-relative"

    parts = Path(sys.prefix).parts
    for i in range(len(parts) - 1):
        if parts[i] == "uv":
            nxt = parts[i + 1]
            if nxt.startswith("archive-v") or nxt.startswith("builds-v"):
                return "uvx"
            if nxt == "tools":
                return "uv-tool"

    exe_str = str(interpreter)
    for sys_loc in ("/usr/bin/", "/usr/local/bin/", "/opt/homebrew/bin/", "/bin/"):
        if exe_str.startswith(sys_loc):
            return "system"

    return "unknown"


@dataclass(frozen=True)
class RuntimeProfile:
    """Single source of truth for every install-context judgment in the wizard.

    Built once at :func:`init` entry (via :func:`_runtime_profile`) and
    threaded through ``state["_profile"]`` so downstream call sites
    (:func:`_check_extras`, :func:`_extra_install_hint`,
    :func:`_emit_cwd_runtime_mismatch_banner`, ``Next steps`` ``run_prefix``)
    read from one consistent struct instead of independently re-deriving the
    cwd / runtime axes.

    #363 Phase 3 introduces this to close the v0.1.18 axis-mismatch class
    of bugs at the source: when there's exactly one place to add a new
    install-context judgment, the next contributor can't accidentally
    re-create the inconsistency in a different code path.

    Fields:

    - ``cwd_install_type`` — what the cwd filesystem says (source repo,
      a project that depends on memtomem, or a PyPI / standalone install).
    - ``cwd_install_dir`` — the workspace root for source/project installs;
      ``None`` for ``pypi``.
    - ``runtime_interpreter`` — ``sys.executable`` as a ``Path`` (raw, no
      ``.resolve()`` — see ``feedback_venv_raw_path_check.md``).
    - ``workspace_venv_path`` — the environment ``uv run --directory
      <cwd_install_dir>`` uses (:func:`_uv_project_environment`) if that
      directory exists, ``None`` otherwise. For a project at a uv workspace
      member it is the workspace root's environment, not ``<member>/.venv``.
      Used to probe extras via that environment's interpreter rather than the
      wizard's own.
    - ``mm_binary_origin`` — how the running ``mm`` was installed/invoked
      (``uv-tool`` / ``uvx`` / ``venv-relative`` / ``system`` / ``unknown``).
    - ``runtime_matches_workspace`` — is ``runtime_interpreter`` that
      environment's interpreter? If True the user is running ``uv run mm``
      from the workspace; if False the wizard's interpreter and the workspace
      environment are different envs.
    - ``workspace_env_error`` — for a source/project install, why its
      environment cannot be used: uv could not report it, or the environment
      path for the workspace root uv named is not usable
      (``workspace_env_unusable`` tells which); ``None`` otherwise. When set,
      ``workspace_venv_path`` is ``None`` and nothing stands in for that
      environment: not ``<cwd_install_dir>/.venv`` and not the wizard's
      interpreter.
    - ``workspace_env_unusable`` — True when uv named the workspace root and
      ``workspace_env_error`` is about the environment path; False when uv could
      not report one, and when there is no error. It only selects the wording:
      both kinds leave the extras not checked (#3905).
    - ``uv_project_environment`` — for a source/project install, the non-empty
      ``UV_PROJECT_ENVIRONMENT`` value the wizard's environment held, as given
      (``workspace_venv_path`` is derived from it); ``None`` otherwise. The
      ``uv run`` registration carries it so the MCP client's server runs in the
      environment the extras were checked in (#3524).
    - ``selected_workspace_env_path`` — the environment path uv selects for
      the workspace root (:func:`_uv_project_environment`), whether or not it
      exists on disk yet; ``None`` for ``pypi`` or when uv could not name the
      root. Used by :func:`_write_config_and_summary` so the sync line names
      the selected environment (for example a custom ``UV_PROJECT_ENVIRONMENT``)
      instead of assuming ``.venv`` (#3525)."""

    cwd_install_type: CwdInstallType
    cwd_install_dir: Path | None
    runtime_interpreter: Path
    workspace_venv_path: Path | None
    mm_binary_origin: MmBinaryOrigin
    runtime_matches_workspace: bool
    workspace_env_error: str | None = None
    uv_project_environment: str | None = None
    workspace_env_unusable: bool = False
    selected_workspace_env_path: Path | None = None


# ``uv workspace dir`` reads manifests only: it runs no build backend, needs no
# lockfile and writes nothing (uv 0.11.16 and 0.12.17, measured with a missing
# lock, a garbage lock and a member whose version is dynamic). ``uv sync
# --dry-run`` was rejected: without ``--frozen`` it ran a setuptools member's
# build backend, which wrote ``<member>/<name>.egg-info`` into the source tree,
# and with ``--frozen`` it fails on a missing or outdated lock.
_UV_DISCOVERY_TIMEOUT_S = 10

# How uv 0.12.17 reads a boolean environment variable (case-insensitive).
_UV_FALSE_VALUES = frozenset({"0", "f", "false", "n", "no", "off"})
_UV_TRUE_VALUES = frozenset({"1", "t", "true", "y", "yes", "on"})


def _uv_workspace_root(directory: Path) -> tuple[Path | None, str | None]:
    """Ask uv which workspace root ``uv run --directory <directory>`` uses.

    Returns ``(root, None)``, or ``(None, reason)`` when uv cannot say. uv's
    own discovery decides membership: ``members`` / ``exclude`` globs, a
    workspace root nested inside a member, a project that is in no workspace
    (its root is itself). An unparseable ancestor ``pyproject.toml`` or a
    ``[tool.uv] managed = false`` project is an error there, so it is unknown
    here too.

    It runs with the wizard's ``PATH`` and environment. An MCP client that
    finds another ``uv`` on its own ``PATH`` can resolve differently.

    ``UV_NO_PROJECT`` and ``UV_ISOLATED`` make ``uv run`` skip the project's
    environment while ``uv workspace dir`` still names the root, so any value
    but one uv reads as false is unknown here. uv 0.12.17 reads ``0``, ``f``,
    ``false``, ``n``, ``no`` and ``off`` (any case) as false, and refuses to run
    with an empty, space-padded or unrecognized value (measured)."""
    for name in ("UV_NO_PROJECT", "UV_ISOLATED"):
        value = os.environ.get(name)
        if value is None or value.lower() in _UV_FALSE_VALUES:
            continue
        if value.lower() in _UV_TRUE_VALUES:
            return None, f"{name} is set, so `uv run` does not use the project's environment"
        return None, f"`uv run` refuses {name}={value!r}"
    uv = shutil.which("uv")
    if uv is None:
        return None, (
            "uv is not on PATH. Install uv or put it on PATH; the MCP command "
            "`mm init` writes runs `uv run` as well"
        )
    cmd = [uv, "workspace", "dir", "--offline", "--directory", str(directory)]
    shown = f"`uv workspace dir --offline --directory {directory}`"
    try:
        # Bytes, not ``text=True``: the locale codec would decode the path
        # before it could be checked as UTF-8.
        result = subprocess.run(cmd, capture_output=True, timeout=_UV_DISCOVERY_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, f"{shown} did not finish in {_UV_DISCOVERY_TIMEOUT_S} s"
    except OSError as exc:
        return None, f"{shown} could not run ({exc.strerror or exc})"
    if result.returncode != 0:
        return None, f"{shown} exited with {result.returncode}; run it to see uv's error"
    try:
        out = result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"{shown} printed a path that is not UTF-8"
    # One line terminated by ``\n``: uv prints ``\n`` on every platform, so a
    # ``\r`` before it belongs to the directory name. Not ``splitlines()``: it
    # also splits on characters a directory name can hold. A NUL can be in no
    # path, and ``os.stat`` would raise ``ValueError`` on it.
    line = out.removesuffix("\n")
    if not line or "\n" in line or "\x00" in line or not Path(line).is_absolute():
        return None, f"{shown} did not print one absolute path"
    return Path(line), None


def _uv_project_environment(root: Path, override: str | None) -> Path:
    """The environment uv uses for the workspace at *root*.

    *override* is ``UV_PROJECT_ENVIRONMENT``: when non-empty, a relative value
    is joined to *root*, an absolute one used as given, ``~`` not expanded;
    else ``<root>/.venv`` — uv's rule in 0.11.16 and 0.12.17. With the
    ``centralized-project-envs`` preview, ``<root>/.venv`` is a symlink to
    the cached environment and resolves to the same interpreter."""
    if override:
        env = Path(override)
        return env if env.is_absolute() else root / env
    return root / ".venv"


def _path_exists(path: Path) -> bool:
    """Whether *path* exists, following symlinks. Raises ``OSError`` when
    that cannot be told — a symlink whose target the user cannot access, a
    symlink loop — rather than calling it absent. Not ``Path.exists()``: for
    the denied symlink it raises ``PermissionError`` on Python 3.12.12 and
    3.13.9 and answers ``False`` on 3.14.7 (measured)."""
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _venv_interpreter_dirs(env: Path) -> tuple[Path, Path]:
    return env / "bin", env / "Scripts"


def _same_directory(a: Path, b: Path) -> bool:
    """Whether *a* and *b* name one directory, through symlinks and aliases."""
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except (OSError, ValueError):
        return False


def _runtime_profile() -> RuntimeProfile:
    """Build a :class:`RuntimeProfile` from the current cwd + interpreter.

    Pure / inputs are ``Path.cwd()`` + ``sys.executable`` + ``sys.prefix``.
    Call once at :func:`init` entry; downstream code reads the cached
    profile from ``state["_profile"]`` directly."""
    src_dir = _detect_source_install()
    proj_dir = _detect_project_install() if src_dir is None else None

    cwd_install_type: CwdInstallType
    cwd_install_dir: Path | None
    if src_dir is not None:
        cwd_install_type = "source"
        cwd_install_dir = src_dir
    elif proj_dir is not None:
        cwd_install_type = "project"
        cwd_install_dir = proj_dir
    else:
        cwd_install_type = "pypi"
        cwd_install_dir = None

    runtime_interpreter = Path(sys.executable)
    workspace_venv_path: Path | None = None
    selected_workspace_env_path: Path | None = None
    workspace_env_error: str | None = None
    workspace_env_unusable = False
    uv_project_environment: str | None = None
    if cwd_install_dir is not None:
        # Read once: the extras check and the registration use this one value.
        uv_project_environment = os.environ.get("UV_PROJECT_ENVIRONMENT") or None
        root, workspace_env_error = _uv_workspace_root(cwd_install_dir)
        if root is not None:
            env = _uv_project_environment(root, uv_project_environment)
            selected_workspace_env_path = env
            # Only a path that is not there is an environment not created yet, the
            # case the summary answers with a sync line and the scripted run accepts
            # (#3523). Anything else that is not a directory — a file there, a file
            # in its parent path, a symlink to a missing target, a path that cannot
            # be read — is unknown: a sync line would be wrong, and the wizard's
            # interpreter must not stand in for it. `uv sync` (0.12.17) stops with
            # "File exists" on a dangling `.venv` link, so the entry itself is
            # checked, not only what it points to.
            try:
                mode = os.stat(env).st_mode
            except FileNotFoundError:
                try:
                    link_mode = os.lstat(env).st_mode
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    workspace_env_error = f"{env} cannot be read ({exc.strerror or exc})"
                else:
                    if stat.S_ISLNK(link_mode):
                        workspace_env_error = f"{env} is a symlink to a missing target"
                    else:
                        workspace_env_error = f"{env} changed while it was being checked"
            except OSError as exc:
                workspace_env_error = f"{env} cannot be read ({exc.strerror or exc})"
            else:
                if stat.S_ISDIR(mode):
                    workspace_venv_path = env
                else:
                    workspace_env_error = f"{env} is not a directory"
        # ``_uv_workspace_root`` returns no error with a root, so an error beside
        # one is about the environment path.
        workspace_env_unusable = root is not None and workspace_env_error is not None

    # The interpreter's own directory against the environment's ``bin`` /
    # ``Scripts``, both normalized; the interpreter's final symlink is not
    # followed (it can point at the base Python). Containment would match an
    # environment nested inside the selected one.
    runtime_matches_workspace = workspace_venv_path is not None and any(
        _same_directory(runtime_interpreter.parent, d)
        for d in _venv_interpreter_dirs(workspace_venv_path)
    )

    mm_binary_origin = _detect_mm_binary_origin(
        runtime_interpreter, runtime_matches_workspace=runtime_matches_workspace
    )

    return RuntimeProfile(
        cwd_install_type=cwd_install_type,
        cwd_install_dir=cwd_install_dir,
        runtime_interpreter=runtime_interpreter,
        workspace_venv_path=workspace_venv_path,
        mm_binary_origin=mm_binary_origin,
        runtime_matches_workspace=runtime_matches_workspace,
        workspace_env_error=workspace_env_error,
        uv_project_environment=uv_project_environment,
        workspace_env_unusable=workspace_env_unusable,
        selected_workspace_env_path=selected_workspace_env_path,
    )


def _mcp_server_command(profile: RuntimeProfile) -> tuple[str, list[str]]:
    """Return an MCP command that preserves the selected runtime environment.

    Workspace installs continue to resolve through ``uv run``. Persistent
    installs reuse the exact interpreter that is running ``mm init`` so the
    generated MCP server sees the same optional extras. Only an ephemeral
    ``uvx`` invocation creates a new environment; that environment is isolated
    and exact-pinned to the current distribution with ``[all]`` enabled. It
    asks uv for Python 3.12: without the request, uv 0.12.13 on macOS resolved
    this requirement against a Python 3.9 that came first on ``PATH`` and
    stopped with "No solution found" (#3489).
    """
    if profile.cwd_install_type in ("source", "project"):
        if profile.cwd_install_dir is None:
            raise click.ClickException(
                "Could not determine the memtomem workspace directory for MCP setup."
            )
        return (
            "uv",
            ["run", "--directory", str(profile.cwd_install_dir), "memtomem-server"],
        )

    if profile.mm_binary_origin == "uvx":
        try:
            version = importlib.metadata.version("memtomem")
        except importlib.metadata.PackageNotFoundError as exc:
            raise click.ClickException(
                "Could not determine the installed memtomem version for an isolated "
                "MCP runtime. Install permanently with `uv tool install --python 3.12 "
                '"memtomem[all]"` and re-run `mm init`.'
            ) from exc
        return (
            "uvx",
            [
                "--python",
                "3.12",
                "--isolated",
                "--from",
                f"memtomem[all]=={version}",
                "memtomem-server",
            ],
        )

    # Keep the raw interpreter path. Resolving it can cross a venv shim or
    # symlink boundary and silently lose the environment (and its extras).
    return str(profile.runtime_interpreter), ["-m", "memtomem.server"]


def _have_module(name: str) -> bool:
    """Return True iff ``name`` is importable in the current interpreter.

    Centralizes the in-process module-presence check shared by the wizard
    (extras probe) and ``mm web`` (web-deps gate). Both used to roll their
    own — the wizard called ``importlib.util.find_spec`` and ``mm web``
    used ``__import__``. ``find_spec`` is the right semantic for the
    "is the package installed" question (cheaper, no side-effects from
    module init code) and is now the single answer site."""
    from importlib.util import find_spec

    try:
        return find_spec(name) is not None
    except (ImportError, ValueError):
        # ImportError: parent package failed to import.
        # ValueError: name is malformed (shouldn't happen but be defensive).
        return False


def _y_refuse_hint(flag: str, extra: str) -> str:
    """Wizard → scripted-run discoverability bridge (#403).

    Interactive wizard warns-and-saves when an extra is missing;
    ``mm init --non-interactive`` refuses with a non-zero exit (#396 / #402).
    A user who copies a wizard choice into a scripted install gets an
    unexpected hard failure without this hint. Surface the asymmetry at the
    wizard warning site. (Named after the legacy ``-y`` spelling; the hint
    text teaches ``--non-interactive`` since the #1631 flag split.)
    """
    return (
        f"  Note: a scripted `mm init --non-interactive {flag}` refuses without "
        f"`memtomem[{extra}]`."
    )


def _echo_openai_embedding_notice() -> None:
    """What choosing OpenAI embeddings sends, and to whom."""
    from memtomem.inference_endpoints import OPENAI_DEFAULT_BASE_URL, classify_url

    host = classify_url("embedding", "openai", OPENAI_DEFAULT_BASE_URL).host
    click.secho(f"  OpenAI embeddings send your note text to {host}:", fg="yellow")
    click.echo("    - the text of every chunk when it is indexed")
    click.echo("    - every search query")
    click.echo("  Keyword search [1] and Local ONNX [2] keep embedding on this machine.")


# ── Step functions ────────────────────────────────────────────────────


def _step_embedding(state: dict) -> None:
    step_header(state, "Embedding Provider")
    click.echo("  Choose how to generate embeddings:")
    click.echo("    [1] Quick start — keyword search only, no setup needed (recommended)")
    click.echo("    [2] Local ONNX — dense search, no server needed (needs the onnx extra)")
    click.echo("    [3] Ollama — local dense embeddings, needs GPU")
    click.echo("    [4] OpenAI — cloud dense embeddings, needs API key")
    choice = nav_prompt("  Select", type=click.IntRange(1, 4), default=1)
    click.echo()
    # Each pass answers again. A mark from an earlier pass, whatever provider this one
    # picks, must not make the summary skip what it finds (a fastembed reranker needs
    # ``onnx`` too).
    state.get("_extras_warned_inline", set()).discard("onnx")

    api_key = ""
    # Enter accepts what a menu offers; only another choice names a model.
    model_named = False

    if choice == 1:
        # BM25-only mode: no embeddings, no external dependencies
        provider = "none"
        model = ""
        dimension = 0
        click.secho("  BM25 keyword search — ready to go, no setup needed.", fg="green")
        click.echo("  You can add dense embeddings later by re-running 'mm init'.")

    elif choice == 2:
        provider = "onnx"
        installed = _inline_extra_installed(state, "fastembed")
        _onnx_available = installed is True
        # Unknown says nothing here and leaves the extra to the summary's own check.
        if installed is False:
            click.secho("  fastembed not installed.", fg="yellow")
            # Use the install-type-aware hint so the inline message matches
            # what the summary would otherwise print, then mark the warning
            # as already surfaced so ``_check_extras`` skips it.
            # A checkout's hint is prose naming a directory, not a command to paste.
            checkout = _extra_hint_target(state) in ("workspace", "project")
            lead = "To enable it" if checkout else "Get it with"
            click.echo(f"  {lead}: {_extra_install_hint(['onnx'], state)}")
            if not _workspace_needs_sync(state):
                click.echo(_y_refuse_hint("--provider onnx", "onnx"))
            click.echo()
            state.setdefault("_extras_warned_inline", set()).add("onnx")

        # Sizes are pulled from ``embedding/aliases.py`` so this wizard
        # text and the runtime "Downloading {model} (~{size} MB)…" banner
        # surfaced by ``GET /api/system/model-readiness`` agree exactly.
        from memtomem.embedding.aliases import ONNX_EMBEDDER_MODELS, format_size

        _all_minilm_size = format_size(ONNX_EMBEDDER_MODELS["all-MiniLM-L6-v2"][2])
        _bge_small_size = format_size(ONNX_EMBEDDER_MODELS["bge-small-en-v1.5"][2])
        _bge_m3_size = format_size(ONNX_EMBEDDER_MODELS["bge-m3"][2])
        _e5_small_size = format_size(ONNX_EMBEDDER_MODELS["multilingual-e5-small"][2])
        _gemma2_size = format_size(ONNX_EMBEDDER_MODELS["embeddinggemma-2"][2])

        configured = _saved_onnx_embedding()
        click.echo("  Available models:")
        if configured is not None:
            kept_label = f"{configured.model} ({configured.dimension}d)"
            click.echo(f"    [0] Keep the configured model — {scrub_text(kept_label)}")
        click.echo(f"    [1] all-MiniLM-L6-v2 — English, fast, tiny (~{_all_minilm_size}, 384d)")
        click.echo(
            f"    [2] bge-small-en-v1.5 — English, better accuracy (~{_bge_small_size}, 384d)"
        )
        click.echo(f"    [3] bge-m3 — multilingual KR/EN/JP/CN (~{_bge_m3_size}, 1024d)")
        click.echo(
            f"    [4] multilingual-e5-small — multilingual CPU default (~{_e5_small_size}, 384d)"
        )
        click.echo(
            f"    [5] embeddinggemma-2 — multilingual, 100+ languages (~{_gemma2_size}, 768d)"
        )
        lowest, default_choice = (1, 4) if configured is None else (0, 0)
        model_choice = nav_prompt(
            "  Select", type=click.IntRange(lowest, 5), default=default_choice
        )
        model_named = model_choice != default_choice

        models = {
            1: ("all-MiniLM-L6-v2", 384),
            2: ("bge-small-en-v1.5", 384),
            3: ("bge-m3", 1024),
            4: ("multilingual-e5-small", 384),
            5: ("embeddinggemma-2", 768),
        }
        if configured is not None:
            models[0] = (configured.model, configured.dimension)
        model, dimension = models[model_choice]

        if model_choice == 3:
            click.secho(
                f"  Note: bge-m3 is ~{_bge_m3_size} (substantial download). "
                "For lightweight EN-only search, choose option 1 or 2.",
                fg="yellow",
            )
        elif model_choice == 5:
            click.secho(
                f"  Note: embeddinggemma-2 is ~{_gemma2_size} and uses about 2 GB of memory "
                "while loaded.",
                fg="yellow",
            )

        if _onnx_available:
            click.secho(f"  Model '{scrub_text(model)}' selected.", fg="green")
            if configured is None or model_choice != 0:
                click.echo("  It will be downloaded automatically on first indexing.")

    elif choice == 3:
        provider = "ollama"
        # The only Ollama precondition that matters is the runtime SERVER (the
        # ``ollama`` binary, ``_ollama_available()`` / ``_ollama_running()``):
        # the embedder talks to it over HTTP via ``httpx`` (a core dependency).
        # The ``ollama`` PyPI client is NOT imported by the embedder, so it is
        # neither required nor gated — ``-y --provider ollama`` writes config
        # and embedding runs once the server is up.
        if not _ollama_available():
            click.secho("  Ollama not found.", fg="yellow")
            click.echo("  Install from https://ollama.com, then run 'mm index' to embed.")
            click.echo("  Saving Ollama config now so you're ready after install.")
            click.echo()
            # Record intent — config is written, embedding runs when Ollama is available.
            model = "nomic-embed-text"
            dimension = 768
        else:
            # Server reachability + model selection + pull are guarded so
            # a failed step doesn't silently advance the wizard (#626).
            # ``StepRetry`` is caught locally so the user doesn't have to
            # re-pick the provider; ``StepBack`` / ``WizardCancel`` bubble
            # to ``run_steps``.
            model = ""
            dimension = 0
            while True:
                try:
                    if not _ollama_running():
                        click.secho("  Ollama not running.", fg="yellow")
                        click.echo("  Start it with 'ollama serve' in another terminal.")
                        fail_step(
                            "Ollama server is not reachable.",
                            retryable=True,
                        )

                    click.echo("  Available models:")
                    click.echo("    [1] nomic-embed-text — English, fast (768d)")
                    click.echo("    [2] bge-m3 — multilingual, higher accuracy (1024d)")
                    model_choice = nav_prompt("  Select", type=click.IntRange(1, 2), default=1)

                    models = {1: ("nomic-embed-text", 768), 2: ("bge-m3", 1024)}
                    model, dimension = models[model_choice]
                    model_named = model_choice != 1

                    has_model = _ollama_has_model(model)
                    if has_model is None:
                        # Tri-state ``None`` = server unreachable / errored.
                        # Surface this distinctly instead of falling through
                        # to a doomed pull (the original #626 misread).
                        fail_step(
                            f"Could not verify whether '{model}' is installed — "
                            "Ollama server returned an error or timed out.",
                            retryable=True,
                        )

                    if has_model:
                        click.secho(f"  Model '{model}' is ready.", fg="green")
                        break

                    pull = nav_confirm(f"  Model '{model}' not found. Pull now?", default=True)
                    if not pull:
                        click.echo(f"  Remember to run: ollama pull {model}")
                        break

                    # Inner retry loop: re-run only the pull action so a
                    # transient network failure doesn't drop the user back
                    # to model selection.
                    while True:
                        try:
                            click.echo(f"  Pulling {model}... (this may take a few minutes)")
                            result = _run(["ollama", "pull", model], timeout=600)
                            if result.returncode == 0:
                                click.secho(
                                    f"  Model '{model}' pulled successfully.",
                                    fg="green",
                                )
                                break
                            fail_step(
                                f"Pull failed: {result.stderr.strip()}",
                                retryable=True,
                            )
                        except StepRetry:
                            continue
                    break
                except StepRetry:
                    continue

    else:
        provider = "openai"
        # The OpenAI embedder calls the HTTP API via ``httpx`` (a core
        # dependency); the ``openai`` PyPI client is NOT imported, so it is not
        # required. The real precondition is an API key, collected below /
        # via ``--api-key``.

        # Disclose before asking for anything: this is the choice that makes
        # note text leave the machine. Declining re-runs the step from the
        # provider picker (``run_steps`` re-invokes on ``StepRetry``).
        _echo_openai_embedding_notice()
        if not nav_confirm("  Send note text to OpenAI for embedding?", default=False):
            click.echo("  Choose another provider.")
            raise StepRetry()
        click.echo()

        click.echo("  Available models:")
        click.echo("    [1] text-embedding-3-small — balanced (1536d)")
        click.echo("    [2] text-embedding-3-large — highest accuracy (3072d)")
        model_choice = nav_prompt("  Select", type=click.IntRange(1, 2), default=1)

        models = {1: ("text-embedding-3-small", 1536), 2: ("text-embedding-3-large", 3072)}
        model, dimension = models[model_choice]
        model_named = model_choice != 1

        api_key = nav_prompt("  OpenAI API key", hide_input=True)
        click.echo("  Testing API key...")

        if _test_openai_key(api_key):
            click.secho("  API key is valid.", fg="green")
        else:
            click.secho("  API key test failed. Check your key and try again.", fg="red")
            if not nav_confirm("  Continue anyway?", default=False):
                raise WizardCancel()

    state["provider"] = provider
    state["model"] = model
    state["dimension"] = dimension
    state["_model_named"] = model_named
    state["api_key"] = api_key
    click.echo()


def _fastembed_cache_hint() -> str:
    """Describe where fastembed model snapshots will land.

    Mirrors the precedence in ``embedding/fastembed_cache.py`` rather than
    calling ``resolve_fastembed_cache_dir()``: that helper creates the
    directory, and a wizard line that only prints a path must not have that
    side effect. Naming the active override matters — a flat
    ``~/.memtomem/cache/fastembed/`` is simply wrong for anyone who set one.
    """
    for env in ("MEMTOMEM_FASTEMBED_CACHE", "FASTEMBED_CACHE_PATH"):
        raw = os.environ.get(env)
        if raw:
            return f"{scrub_text(raw)}, from ${env}"
    return "~/.memtomem/cache/fastembed/ by default, override with $MEMTOMEM_FASTEMBED_CACHE"


def _step_reranker(state: dict) -> None:
    step_header(state, "Reranker (optional)")
    click.echo("  Cross-encoder reranking sharpens search relevance after BM25+dense fusion.")
    click.echo("  Runs locally via fastembed ONNX — no API key, no server.")
    enabled = nav_confirm("  Enable reranker?", default=False)
    if not enabled:
        state["rerank_enabled"] = False
        click.echo()
        return

    # Sizes pulled from ``embedding/aliases.py:FASTEMBED_RERANKER_SIZES``
    # so the wizard and the readiness banner agree.
    from memtomem.embedding.aliases import FASTEMBED_RERANKER_SIZES, format_size
    from memtomem.search.reranker.fastembed import GTE_MULTILINGUAL_RERANKER

    _en_size = format_size(FASTEMBED_RERANKER_SIZES["Xenova/ms-marco-MiniLM-L-6-v2"])
    _multi_size = format_size(FASTEMBED_RERANKER_SIZES[GTE_MULTILINGUAL_RERANKER])

    click.echo()
    click.echo("  Available models:")
    click.echo(f"    [1] English (Xenova/ms-marco-MiniLM-L-6-v2) — {_en_size}")
    click.echo(f"    [2] Multilingual ({GTE_MULTILINGUAL_RERANKER}) — {_multi_size}")
    click.echo("        Recommended for Korean/Chinese/Japanese/mixed content.")
    # #2650: gte replaced jina here for size and license, at a measured cost in
    # Korean accuracy — say so where the choice is made.
    click.echo("        Smaller than jinaai/jina-reranker-v2-base-multilingual (1.1 GB,")
    click.echo("        non-commercial license) but less accurate on Korean in memtomem's")
    click.echo("        retrieval benchmark. To use jina instead, set rerank.model in")
    click.echo("        config.json or MEMTOMEM_RERANK__MODEL.")
    click.echo("        License: the base model is Apache-2.0; this community export")
    click.echo("        declares no license of its own.")
    choice = nav_prompt("  Select", type=click.IntRange(1, 2), default=1)

    models = {
        1: "Xenova/ms-marco-MiniLM-L-6-v2",
        2: GTE_MULTILINGUAL_RERANKER,
    }
    state["rerank_enabled"] = True
    state["rerank_model"] = models[choice]
    click.secho(f"  Reranker '{models[choice]}' selected.", fg="green")
    if choice == 1:
        # The measured gain needs the larger pool, but writing it here would
        # overwrite a pool the user chose, or pass a lower ``max_pool``.
        pool_cmd = _cli_command(state, "config set rerank.min_pool 50")
        click.echo("  Queries in Korean or another non-Latin script skip this model.")
        click.echo(
            "  It reranks 20 candidates by default. With 50 it found more of the evidence in"
        )
        click.echo(
            "  memtomem's English benchmark, and added about 0.5 s per search instead of 0.2 s:"
        )
        click.echo(f"    {pool_cmd}")
        click.echo("  rerank.max_pool must be at least 50 for that.")
    click.echo(f"  Model downloads on first use ({_fastembed_cache_hint()}).")
    click.echo()


def _non_directory_ancestor(path: Path) -> Path | None:
    """The nearest existing ancestor of *path* when it is not a directory (a regular
    file, say), else ``None``. Under such an ancestor ``mkdir`` can never succeed.
    An ancestor that cannot be inspected is not judged here: the create step reports
    whatever ``mkdir`` then raises."""
    for parent in path.parents:
        try:
            if parent.exists():
                return None if parent.is_dir() else parent
        except OSError:
            return None
    return None


def _step_memory_dir(state: dict) -> None:
    step_header(state, "Memory Directory")
    # Every visit decides afresh: going back and choosing another path must not
    # leave the earlier path to be created (#4023).
    state.pop("_create_memory_dir", None)
    click.echo("  Where are the files you want to index?")
    # A path that can never be a directory is asked for again here, so it is neither
    # saved to the config nor left to fail after the config is written (#4023).
    while True:
        memory_dir = nav_prompt("  Directory", default="~/memories")
        if "\x00" in memory_dir:
            click.secho("  A directory path cannot contain a NUL character.", fg="red")
            continue
        memory_path = Path(memory_dir).expanduser()
        if memory_path.exists():
            break
        blocking = _non_directory_ancestor(memory_path)
        if blocking is None:
            break
        click.secho(
            f"  '{scrub_text(str(blocking))}' is not a directory, so no directory can be "
            "created under it.",
            fg="red",
        )
    if not memory_path.exists():
        create = nav_confirm(
            f"  '{scrub_text(memory_dir)}' doesn't exist. Create it?", default=True
        )
        if create:
            # Created by ``_apply_deferred_wizard_writes`` once the config is
            # saved, so a quit at a later step leaves nothing behind (#4023).
            state["_create_memory_dir"] = memory_dir
            click.echo(f"  Will create {scrub_text(str(memory_path))} when setup finishes.")
    state["memory_dir"] = memory_dir
    click.echo()


# Namespace policy rule templates applied when the user accepts a provider
# category. Pairs with ``indexing.memory_dirs`` entries added in the same
# wizard step so auto_ns doesn't collapse ``~/.claude/projects/FOO/memory/**``
# to the generic ``default`` namespace (issue #296).
#
# Each category maps to an ORDERED tuple of ``(path_glob, namespace)`` rules.
# Order is significant: the indexer resolves the first matching rule
# (``_resolve_namespace``), so per-subdir rules MUST precede the catch-all.
#
# ``claude-memory`` uses ``{ancestor:1}`` (the project-id folder above the
# generic ``memory`` basename). ``codex`` splits ``~/.codex/memories/`` by its
# first-level subdir: that tree mixes three distinct memory classes —
# ``rollout_summaries/`` (per-session episodic recaps) and ``extensions/``
# (ad-hoc note inbox) alongside the consolidated top-level memory — and
# folding all of them into one ``codex`` namespace defeats per-class
# search/decay. The split uses literal namespaces (no new placeholder), so the
# ``_VALID_PRESET_PLACEHOLDERS`` lock below stays satisfied; RFC #304's broader
# vendor/product hierarchy can still supersede these later.
_PROVIDER_RULE_TEMPLATES: dict[str, tuple[tuple[str, str], ...]] = {
    "claude-memory": (("~/.claude/projects/*/memory/**", "claude:{ancestor:1}"),),
    "claude-plans": (("~/.claude/plans/**", "claude-plans"),),
    "codex": (
        ("~/.codex/memories/rollout_summaries/**", "codex:rollout_summaries"),
        ("~/.codex/memories/extensions/**", "codex:extensions"),
        ("~/.codex/memories/**", "codex:global"),
    ),
}

# Lock placeholders permitted in the preset table until RFC #304 settles the
# hierarchy format. New templates beyond ``{ancestor:1}`` should get an
# explicit review rather than a silent extension.
_VALID_PRESET_PLACEHOLDERS: frozenset[str] = frozenset({"{ancestor:1}"})

assert all(
    not any(tok in ns for tok in ("{", "}")) or any(tok in ns for tok in _VALID_PRESET_PLACEHOLDERS)
    for rules in _PROVIDER_RULE_TEMPLATES.values()
    for _, ns in rules
), "preset namespaces may only use _VALID_PRESET_PLACEHOLDERS until #304 decides the hierarchy"

# Legacy wizard presets that a newer preset replaces. When a prior ``mm init``
# wrote one of these and the user re-runs after upgrading, the exact old rule
# is dropped during merge so its replacement lands in the correct
# first-match-wins position instead of shadowing (or being shadowed by) the
# stale rule. Keyed by provider category; a rule is only removed when that
# category's preset is being (re-)applied this run. Matching is exact on BOTH
# namespace and path_glob (after ``~`` expansion), so a hand-edited rule is
# never touched.
_SUPERSEDED_PRESET_RULES: dict[str, tuple[tuple[str, str], ...]] = {
    # codex was a single flat ``codex`` catch-all before the per-subdir split.
    "codex": (("~/.codex/memories/**", "codex"),),
}


def _expand_glob_for_compare(path_glob: str) -> str:
    """Return ``path_glob`` with ``~`` expanded for dedup comparison.

    Storage keeps the literal ``~`` form (matches what the user typed and
    what the current wizard writes), but dedup should treat
    ``~/.codex/memories/**`` and ``/Users/foo/.codex/memories/**`` as the
    same rule so re-running ``mm init`` is idempotent regardless of which
    form earlier runs or manual edits produced.
    """
    v = path_glob.strip()
    if v == "~" or v.startswith("~/"):
        v = str(Path(v).expanduser())
    return v


def _rule_matches_existing(new_path_glob: str, existing_rules: list[dict]) -> bool:
    """Return True if ``new_path_glob`` is already covered by an existing rule.

    Comparison is on ``path_glob`` only (after ``~`` expansion on both sides).
    When a user already has a rule for the same glob with a different
    namespace, the wizard respects that rule and skips the preset — the
    user's manual override wins. Returning True signals "skip the wizard
    rule"; the caller reports it in the banner so the skip isn't silent.
    """
    target = _expand_glob_for_compare(new_path_glob)
    for rule in existing_rules:
        existing_glob = rule.get("path_glob")
        if not isinstance(existing_glob, str):
            continue
        if _expand_glob_for_compare(existing_glob) == target:
            return True
    return False


def _proposed_rules_for_category(category: str) -> list[dict]:
    """Return the ordered ``{path_glob, namespace}`` rule dicts for a category.

    A category may map to multiple rules (e.g. Codex splits its memories
    directory into per-subdir namespaces). Returns an empty list for
    categories with no preset. Order is preserved and significant: callers
    MUST keep it so first-match-wins resolution places specific subdir rules
    before the catch-all.
    """
    return [
        {"path_glob": path_glob, "namespace": namespace}
        for path_glob, namespace in _PROVIDER_RULE_TEMPLATES.get(category, ())
    ]


def _superseded_category(rule: dict, proposed_categories: set[str]) -> str | None:
    """Return the category whose superseded-preset list contains *rule*.

    Only categories in *proposed_categories* (the ones whose preset is being
    applied this run) are considered. Matches exactly on namespace and on
    path_glob after ``~`` expansion, so a user's customised rule is never
    removed. Returns ``None`` when *rule* is not a superseded legacy preset.
    """
    pg = rule.get("path_glob")
    ns = rule.get("namespace")
    if not isinstance(pg, str) or not isinstance(ns, str):
        return None
    target = _expand_glob_for_compare(pg)
    for cat in proposed_categories:
        for old_glob, old_ns in _SUPERSEDED_PRESET_RULES.get(cat, ()):
            if old_ns == ns and _expand_glob_for_compare(old_glob) == target:
                return cat
    return None


def _normalize_glob_for_prefix(path_glob: str) -> str:
    """Expand ``~``, fold case, and unify separators for prefix comparison.

    Crucially normalises ``\\`` → ``/``: ``_expand_glob_for_compare`` runs
    ``Path.expanduser()``, which on Windows yields backslash separators
    (``C:\\Users\\me\\.codex\\memories\\**``). The prefix/suffix logic below
    is separator-sensitive, so without this the ``/**`` check silently fails
    on Windows and shadowing is never detected.
    """
    return _expand_glob_for_compare(path_glob).replace("\\", "/").lower().rstrip("/")


def _recursive_glob_prefix(path_glob: str) -> str | None:
    """Return the directory prefix of a recursive ``BASE/**`` glob, else None.

    ``~`` is expanded, separators unified, and case folded so the result is
    comparable across the tilde/absolute/Windows forms a config may store.
    Returns ``None`` for non-recursive globs (``BASE/*`` or a bare path),
    which never act as a catch-all over a nested subtree.
    """
    g = _normalize_glob_for_prefix(path_glob)
    if g.endswith("/**"):
        return g[: -len("/**")]
    return None


def _glob_shadows(outer_glob: str, inner_glob: str) -> bool:
    """True if recursive *outer_glob* covers everything *inner_glob* matches.

    Pure prefix logic on the expanded directory bases — enough to catch a
    user-kept ``~/.codex/memories/** -> custom`` catch-all shadowing a freshly
    proposed ``~/.codex/memories/<subdir>/**`` rule (first-match-wins would
    leave the subdir rule dead). Conservative: only recognises the recursive
    catch-all case, so it never drops a rule that would actually be reachable.
    """
    outer = _recursive_glob_prefix(outer_glob)
    if outer is None:
        return False
    inner = _recursive_glob_prefix(inner_glob)
    inner_base = inner if inner is not None else _normalize_glob_for_prefix(inner_glob)
    return inner_base == outer or inner_base.startswith(outer + "/")


def _emit_rules_banner(
    proposed: list[tuple[str, dict]],
    skipped: list[tuple[str, dict]],
    replaced: list[tuple[str, dict]] | None = None,
    shadowed: list[tuple[str, dict]] | None = None,
) -> None:
    """Print the pre-write rules banner.

    ``proposed``, ``skipped``, ``replaced``, and ``shadowed`` carry
    ``(category, rule_dict)`` pairs. ``replaced`` lists legacy preset rules
    being removed so a newer preset can take their place (e.g. the codex
    flat→split migration); each ``rule_dict`` there is the *old* rule.
    ``shadowed`` lists proposed rules that were *not* written because an
    existing rule already covers their tree (first-match-wins) — surfaced so
    the wizard never silently drops a rule it would otherwise claim to add.
    Banner is emitted only when there is something to report; an all-skipped
    run still prints a one-liner so the user knows the wizard looked at rules
    but decided existing ones covered them.
    """
    replaced = replaced or []
    shadowed = shadowed or []
    if not proposed and not skipped and not replaced and not shadowed:
        return
    click.echo("  Namespace rules:")
    if not proposed and not replaced and not shadowed and skipped:
        n = len(skipped)
        click.secho(
            f"    {n} rule(s) already managed, nothing to add.",
            fg="yellow",
        )
        click.echo()
        return
    for _, rule in replaced:
        line = (
            f"    ↻ {scrub_text(rule['path_glob']):<40} "
            f"(replaced legacy '{scrub_text(rule['namespace'])}' rule)"
        )
        click.secho(line, fg="cyan")
    for _, rule in proposed:
        line = f"    + {scrub_text(rule['path_glob']):<40} → {rule['namespace']}"
        click.secho(line, fg="green")
    for _, rule in skipped:
        line = f"    ⏭ {scrub_text(rule['path_glob']):<40} (existing rule kept)"
        click.secho(line, fg="yellow")
    for _, rule in shadowed:
        line = (
            f"    ⚠ {scrub_text(rule['path_glob']):<40} (shadowed by an existing rule — not added)"
        )
        click.secho(line, fg="yellow")
    click.echo()


def _step_provider_dirs(state: dict) -> None:
    """Opt-in indexing of provider memory folders detected on this machine.

    Replaces the legacy silent ``ensure_auto_discovered_dirs`` runtime path.
    Per-category prompts (Claude Code memory, Claude plans, Codex memories)
    let the user pick exactly which surfaces to make searchable. Categories
    with zero detected directories are skipped silently — the step is a
    no-op on machines without any of these tools installed.

    When a category is accepted and has a matching preset in
    ``_PROVIDER_RULE_TEMPLATES``, the corresponding ``NamespacePolicyRule``
    is collected into ``state['provider_rules']`` for the write step to
    merge into ``namespace.rules``. This addresses #296: auto_ns collapses
    to ``default`` for memory_dirs whose basename is non-discriminating
    (``memory`` / ``plans`` / ``memories``).
    """
    step_header(state, "Provider Memory Folders")
    from memtomem.config import _detect_provider_dirs

    grouped = _detect_provider_dirs()
    available = {cat: dirs for cat, dirs in grouped.items() if dirs}

    if not available:
        click.echo("  No AI tool memory folders detected on this machine.")
        click.echo("  (Skipping — re-run `mm init` after installing Claude Code or Codex CLI.)")
        state["provider_dirs"] = []
        click.echo()
        return

    click.echo("  Make memory from other AI tools searchable through memtomem?")
    click.echo("  Each option is opt-in; declined folders stay out of search.")
    click.echo()

    selected: list[Path] = []
    accepted_categories: list[str] = []

    if "claude-memory" in available:
        n = len(available["claude-memory"])
        suffix = "project" if n == 1 else "projects"
        if nav_confirm(
            f"  Claude Code per-project memory ({n} {suffix} with .md content)?",
            default=False,
        ):
            selected.extend(available["claude-memory"])
            accepted_categories.append("claude-memory")

    if "claude-plans" in available:
        if nav_confirm(
            "  Claude Code plans (~/.claude/plans/)?",
            default=False,
        ):
            selected.extend(available["claude-plans"])
            accepted_categories.append("claude-plans")

    if "codex" in available:
        if nav_confirm(
            "  Codex CLI memories (~/.codex/memories/)?",
            default=False,
        ):
            selected.extend(available["codex"])
            accepted_categories.append("codex")

    state["provider_dirs"] = [str(p) for p in selected]
    state["provider_rules"] = [
        (cat, rule) for cat in accepted_categories for rule in _proposed_rules_for_category(cat)
    ]
    if selected:
        click.secho(f"  Added {len(selected)} provider folder(s) to memory_dirs.", fg="green")
        click.echo("  New Claude Code projects created later won't be auto-indexed —")
        click.echo(
            "  re-run `mm init`, set MEMTOMEM_INDEXING__MEMORY_DIRS, or add them in the Web UI."
        )
    click.echo()


def _file_uri_db_path(value: str) -> bool:
    """Whether storage would refuse ``value`` as a ``file:`` URI (#4012).

    The same transform and predicate as ``SqliteBackend.initialize()``: ``Path``
    normalizes ``./file:x`` to ``file:x``. A ``~user`` that cannot be expanded is
    judged unexpanded, which is not a ``file:`` URI.
    """
    from memtomem._store_identity import is_file_uri_target

    try:
        path = Path(value).expanduser()
    except RuntimeError:
        path = Path(value)
    return is_file_uri_target(path)


def _default_db_path() -> str:
    """The SQLite DB path init saves when none is given: under the home directory."""
    return str(Path("~/.memtomem").expanduser() / "memtomem.db")


def _default_db_path_refusal() -> str | None:
    """Why the generated default cannot be saved, or ``None`` when it can (#4022).

    A relative home directory that starts with ``file:`` makes the default a
    ``file:`` path, which storage refuses at the first open (#3977). On Windows
    the config directory under that home cannot be created either, so only the
    home directory is named as the way out there.
    """
    default = _default_db_path()
    if not _file_uri_db_path(default):
        return None
    from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

    way_out = "Set the home directory to an absolute path"
    if sys.platform != "win32":
        way_out += ", or pass --db-path with an absolute path"
    return (
        f"{FILE_URI_STORE_REFUSAL}\n"
        f"  The default path {scrub_text(default)} is under the home directory, which is "
        f"a relative path starting with `file:`. {way_out}."
    )


def _step_storage(state: dict) -> None:
    from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

    step_header(state, "Storage")
    db_default = _default_db_path()
    while True:
        value = nav_prompt("  SQLite DB path", default=db_default)
        if _file_uri_db_path(value):
            # Storage would refuse it at the first open (#3977); ask again rather
            # than save it.
            click.echo(click.style(f"  {FILE_URI_STORE_REFUSAL}", fg="red"))
            continue
        break
    state["db_path"] = value
    click.echo()


def _step_namespace(state: dict) -> None:
    step_header(state, "Namespace")
    click.echo("  Organize memories into scoped groups (work, personal, project).")
    state["enable_auto_ns"] = nav_confirm(
        "  Auto-assign namespace from folder name? (~/docs → 'docs')", default=False
    )
    while True:
        value = nav_prompt("  Default namespace", default="default")
        try:
            validate_default_namespace_write(value)
        except ValueError as exc:
            # The same check ``mm config set`` applies (#2946); ask again
            # rather than write a default the indexer would skip.
            click.echo(click.style(f"  {scrub_text(str(exc))}", fg="red"))
            continue
        break
    state["default_ns"] = value
    click.echo()


def _step_search(state: dict) -> None:
    step_header(state, "Search")
    state["top_k"] = nav_prompt("  Results per search", type=click.INT, default=10)
    state["decay_enabled"] = nav_confirm(
        "  Enable time-decay? (older memories rank lower)", default=False
    )
    click.echo()


def _step_language(state: dict) -> None:
    step_header(state, "Language")
    click.echo("  Search tokenizer:")
    click.echo("    [1] Unicode (default — English and most languages)")
    click.echo("    [2] Korean (kiwipiepy — better Korean word splitting)")
    lang_choice = nav_prompt("  Select", type=click.IntRange(1, 2), default=1)
    tokenizer = "unicode61" if lang_choice == 1 else "kiwipiepy"

    if tokenizer == "kiwipiepy":
        installed = _inline_extra_installed(state, "kiwipiepy")
        if installed is True:
            click.secho("  kiwipiepy is installed.", fg="green")
        elif installed is False:
            click.secho("  kiwipiepy not installed.", fg="yellow")
            if not _workspace_needs_sync(state):
                click.echo(_y_refuse_hint("--tokenizer kiwipiepy", "korean"))
    state["tokenizer"] = tokenizer
    click.echo()


def _step_settings(state: dict) -> None:
    step_header(state, "Claude Code Hooks")

    # Skip entirely if Claude Code is not installed
    claude_dir = Path.home() / ".claude"
    if not claude_dir.is_dir():
        click.echo("  Claude Code not detected (~/.claude/ missing). Skipping.")
        state["settings_hooks"] = False
        click.echo()
        return

    click.echo("  memtomem can manage Claude Code hooks via .memtomem/settings.json.")
    click.echo("  Hooks are merged into ~/.claude/settings.json additively.")
    state["settings_hooks"] = nav_confirm(
        "  Configure Claude Code hooks via memtomem?", default=False
    )
    if state["settings_hooks"]:
        # Written by ``_apply_settings_hooks`` once the config is saved, so a quit
        # at a later step leaves nothing behind (#4023).
        click.echo("  Hooks will be set up when setup finishes.")
    click.echo()


def _apply_settings_hooks(state: dict) -> None:
    """Write the hooks the settings step confirmed: create the canonical
    ``.memtomem/settings.json`` in the working directory when it is missing, then
    merge it into the user-scope runtime settings.

    Runs after ``config.json`` is written, outside ``run_steps``, so a failure is
    reported and the rest of ``mm init`` goes on: the config is already saved and
    ``mm context sync --include=settings`` applies the hooks later."""
    from memtomem.context.privacy_scan import PrivacyScanError
    from memtomem.context.settings import CANONICAL_SETTINGS_FILE, generate_all_settings

    project_root = Path.cwd()
    canonical = project_root / CANONICAL_SETTINGS_FILE
    try:
        canonical.parent.mkdir(parents=True, exist_ok=True)
        if not canonical.exists():
            canonical.write_text(json.dumps({"hooks": {}}, indent=2) + "\n", encoding="utf-8")
            click.secho(f"  Created {CANONICAL_SETTINGS_FILE}", fg="green")
    except OSError as exc:
        click.secho(
            f"  Could not write '{CANONICAL_SETTINGS_FILE}': {scrub_text(str(exc))}", fg="red"
        )
        click.echo("  Hooks were not set up. Create the file, then run")
        click.echo("  'mm context sync --include=settings' to apply.")
        click.echo()
        return

    # The v1 default scope is hardcoded here (ADR-0010 §3) rather than loaded from
    # the config the wizard just wrote. Users can flip the scope post-install via
    # ``mm config set hooks.target_scope …`` and re-run sync.
    try:
        results = generate_all_settings(project_root, scope="user", surface="cli_init_settings")
    except PrivacyScanError as exc:
        # A pre-existing canonical with a secret in it: Gate A refused the
        # fan-out before writing anything (#3343). Report it and go on.
        click.secho(f"  {scrub_text(exc.message)}", fg="red")
        click.echo()
        return
    except OSError as exc:
        # e.g. an existing canonical that cannot be read, or a runtime's settings
        # file that cannot be written after earlier ones were (#4023).
        click.secho(f"  Setting up the Claude Code hooks stopped: {scrub_text(str(exc))}", fg="red")
        click.echo("  Some settings files may already have been updated. Fix the error,")
        click.echo("  then run 'mm context sync --include=settings' to apply.")
        click.echo()
        return
    # A target is a path and a reason can embed one (a malformed canonical names
    # its own), so both are shown through `scrub_text` (#3512).
    for name, r in results.items():
        if r.status == "ok":
            click.secho(f"  Merged → {scrub_text(str(r.target))}", fg="green")
        elif r.status == "skipped":
            click.secho(f"  skipped {name}: {scrub_text(r.reason)}", fg="yellow")
        elif r.status == "needs_confirmation":
            # The host-write guard refused this target. Surface it instead
            # of silently dropping the status (#1123 B7-4) — the user-scope
            # fan-out can legitimately hit a host file that needs opt-in.
            click.secho(
                f"  {name}: needs confirmation — re-run "
                "`mm context sync --include=settings` to apply",
                fg="yellow",
            )
        else:
            # Defensive: never swallow an unrecognized status (e.g. error).
            click.secho(f"  {name}: {r.status}: {scrub_text(r.reason)}", fg="yellow")

    click.echo()
    click.echo("  Empty hooks file created. Add hooks to .memtomem/settings.json,")
    click.echo("  then run 'mm context sync --include=settings' to apply.")
    click.echo()


def _apply_deferred_wizard_writes(state: dict) -> None:
    """Apply the writes wizard steps confirmed, right after ``config.json`` is
    saved: the memory directory the user agreed to create, and the Claude Code
    hooks. Deferred so that quitting the wizard, or a run that ends before the
    config is saved, leaves none of them behind (#4023)."""
    pending_dir = state.get("_create_memory_dir")
    if pending_dir:
        memory_path = Path(pending_dir).expanduser()
        shown = scrub_text(str(memory_path))
        try:
            memory_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            click.secho(f"  Could not create '{shown}': {scrub_text(str(exc))}", fg="red")
            click.echo("  The config is saved. Create the directory, then index it with:")
            click.echo(f"    mm index -- {_hint_quote(memory_path)}")
        else:
            click.secho(f"  Created {shown}", fg="green")
    if state.get("settings_hooks"):
        _apply_settings_hooks(state)


def _step_mcp(state: dict) -> None:
    # #449/#3515: ``init`` pre-sets ``state["mcp_choice"]`` from ``--mcp`` before any
    # branch runs its steps. Skip the prompt so the flag isn't silently discarded. The
    # ``--non-interactive`` branch omits this step entirely.
    if "mcp_choice" in state:
        return
    step_header(state, "Connect to AI Editor")
    click.echo("  How do you want to connect memtomem?")
    claude_found = _claude_cli_found()
    if claude_found:
        click.echo("    [1] Claude Code (run 'claude mcp add' automatically)")
    else:
        click.echo("    [1] Claude Code (claude CLI not found on PATH)")
    click.echo("    [2] Generate .mcp.json here (Claude Code project scope;")
    click.echo("        copy into your editor's config file for Cursor / Windsurf / others)")
    click.echo("    [3] Skip — I'll configure it manually")
    click.echo("        (pick this if the memtomem Claude Code *plugin* is installed —")
    click.echo("        it already bundles the server, and a manual entry would run a")
    click.echo("        second copy against the same store)")
    click.echo("    [4] Kimi Code (write ~/.kimi-code/mcp.json or $KIMI_CODE_HOME/mcp.json)")
    if claude_found:
        click.echo("    [5] Claude Code plugin (recommended: the server and the memory workflows;")
        click.echo("        installs memtomem@memtomem for your user account)")
    else:
        click.echo("    [5] Claude Code plugin (claude CLI not found on PATH)")
    # The plugin, not [1]: `mm doctor --claude-mcp` reports a server registered by
    # [1] as a duplicate risk, because the plugin the README installs would run a
    # second one beside it.
    default = 5 if claude_found else 3
    state["mcp_choice"] = nav_prompt("  Select", type=click.IntRange(1, 5), default=default)
    click.echo()


def _claude_desktop_config_hint() -> str:
    """Return the Claude Desktop config path for the current OS.

    Claude Desktop is the only editor in ``_emit_mcp_paste_hints`` whose
    config location is OS-specific; Cursor / Windsurf / Antigravity CLI /
    Gemini CLI / Kimi Code all use a single ``~/<dot-dir>/...`` layout that
    works on every platform."""
    if sys.platform == "darwin":
        return "~/Library/Application Support/Claude/claude_desktop_config.json"
    if sys.platform == "win32":
        return r"%APPDATA%\Claude\claude_desktop_config.json"
    return "~/.config/Claude/claude_desktop_config.json"


def _emit_plugin_coexistence_note() -> None:
    """Point manual users at the read-only check before installing a plugin."""
    click.echo("  Before installing the memtomem Claude plugin, check for duplicates:")
    click.echo("    mm doctor --claude-mcp")


def _preflight_mcp_choice(choice: int, *, registration: bool = False) -> bool:
    if choice not in (1, 2, 5):
        return True
    from memtomem.cli._claude_mcp import preflight

    return preflight(registration=registration)


def _emit_mcp_paste_hints() -> None:
    """Print per-editor paste targets for the generated ``.mcp.json``.

    Claude Code auto-loads a project-root ``.mcp.json``; other editors do not
    and expect their own config file. Shown after every path that writes the
    file so users know the generated JSON is a template, not a drop-in config
    for Cursor/Windsurf/Claude Desktop/Antigravity CLI/Gemini CLI/Kimi Code.

    Antigravity CLI (``agy``, Google's successor to Gemini CLI) reads MCP
    servers from ``~/.gemini/config/mcp_config.json`` (key
    ``mcpServers``) — distinct from the Antigravity IDE's
    ``~/.gemini/antigravity/mcp_config.json``. An entry there loads with or
    without ``"type": "stdio"`` (``agy mcp add`` writes none), so the
    generated ``.mcp.json`` pastes as-is. Gemini CLI's
    ``~/.gemini/settings.json`` is deprecated upstream on 2026-06-18 for
    free/Pro/Ultra tiers (enterprise Gemini Code Assist keeps it)."""
    click.echo("    Cursor          → paste into ~/.cursor/mcp.json")
    click.echo("    Windsurf        → paste into ~/.codeium/windsurf/mcp_config.json")
    click.echo(f"    Claude Desktop  → paste into {_claude_desktop_config_hint()}")
    click.echo("    Antigravity CLI → paste into ~/.gemini/config/mcp_config.json")
    click.echo("    Gemini CLI      → paste into ~/.gemini/settings.json (deprecated 2026-06-18)")
    click.echo("    Kimi Code       → paste into ~/.kimi-code/mcp.json")
    click.echo("  (Claude Code picks up ./.mcp.json in this project automatically.)")


# ── Local model availability ──────────────────────────────────────────


def _fall_back_when_model_unavailable(state: dict) -> None:
    """Set up keyword search when the chosen local model cannot be loaded.

    For a store that already holds vectors, nothing is saved.
    """
    from memtomem.cli import _model_check
    from memtomem.embedding.aliases import approx_size_mb, format_size, resolve_embedder_id

    state.pop("_model_fallback", None)
    if (state.get("provider") or "").lower() != "onnx" or _model_check.model_set_by_environment():
        return
    if _saved_onnx_variant() != "fp32":
        return  # A quantized variant loads from its local artifact directory.
    model, dimension = state["model"], state["dimension"]
    download = not state["non_interactive"] or state.get("_download_model", False)
    if download and not _model_check.model_cached(model):
        size = approx_size_mb(resolve_embedder_id(model))
        about = f" (about {format_size(size)}, once)" if size else ""
        click.echo(f"  Downloading the semantic search model {model}{about}.")
        click.echo("  Ctrl-C skips it and sets up keyword search.")
    reason = _model_check.local_model_problem(model, dimension, download=download)
    if reason is None:
        return

    click.secho(f"  The semantic search model {model} is not available: {reason}.", fg="yellow")
    try:
        stored = _model_check.model_of_stored_vectors(Path(state["db_path"]).expanduser())
    except (OSError, RuntimeError, ValueError):
        stored = ("", "")
    if stored is None:
        click.secho("  Setting up keyword search instead; it works without the model.", fg="yellow")
        click.echo()
        state["_model_fallback"] = {"model": model, "reason": reason}
        state["provider"], state["model"], state["dimension"] = "none", "", 0
        return
    used = scrub_text("/".join(stored)) if all(stored) else "a model that could not be read"
    raise click.ClickException(
        f"The store holds vectors of {used}, so no settings were changed. Run this again when "
        f"{model} can be downloaded."
    )


def semantic_search_commands(state: dict) -> list[str]:
    """What turns on, later, the model :func:`_fall_back_when_model_unavailable` left off.

    An ordinary model switch, with the settings this run saved spelled out:
    ``mm init`` puts back the default of every one it is not given. Each command
    can be run again, so an interrupted switch is finished by starting over.
    """
    model = state["_model_fallback"]["model"]
    preset = state.get("_preset_applied") or "minimal"
    spec = get_preset(preset)
    args = ["init", "--non-interactive", "--preset", preset]
    if (spec.provider, spec.model) != ("onnx", model):
        args += ["--provider", "onnx", "--model", model]
    for flag, value, default in (
        ("--memory-dir", state["memory_dir"], "~/memories"),
        ("--db-path", state["db_path"], _default_db_path()),
        ("--tokenizer", state["tokenizer"], spec.tokenizer),
        ("--namespace", state["default_ns"], spec.default_namespace),
        ("--top-k", state["top_k"], spec.default_top_k),
    ):
        if value != default:
            args += [flag, str(value)]
    if state["enable_auto_ns"] and not spec.enable_auto_ns:
        args.append("--auto-ns")
    if state["decay_enabled"] and not spec.decay_enabled:
        args.append("--decay")
    if not spec.autodetect_providers:
        for category in dict.fromkeys(cat for cat, _rule in state.get("provider_rules") or []):
            args += ["--include-provider", category]
    folders = dict.fromkeys([state["memory_dir"], *(state.get("provider_dirs") or [])])
    commands = [args, ["embedding-reset", "--mode", "apply-current"]]
    lines = [" ".join(map(_hint_quote, command)) for command in commands]
    lines += [f"index --force {_index_path_arg(folder)}" for folder in folders]
    return [_cli_command(state, line) for line in lines]


def echo_semantic_search_commands(state: dict) -> None:
    from memtomem.cli._model_check import model_of_stored_vectors

    click.secho(f"  Semantic search is off: {state['_model_fallback']['reason']}.", fg="yellow")
    db_path = Path(state["db_path"]).expanduser()
    if _active_db_status(db_path).status != "checked" or model_of_stored_vectors(db_path):
        # The commands reset the active store, which would delete its vectors.
        click.echo(
            "  The active database is not the one set up here, or it holds vectors. Check it:"
        )
        click.echo(f"    {_cli_command(state, 'embedding-reset --mode status')}")
        return
    click.echo("  To turn it on when the model can be downloaded, close your agents and `mm web`,")
    click.echo("  then run these in order. If one fails, stop and start again from the first:")
    for command in semantic_search_commands(state):
        click.echo(f"    {command}")
    click.echo("  Run the last command for any other folder you have indexed too.")


def _saved_onnx_variant() -> str:
    try:
        data = json.loads((Path.home() / ".memtomem/config.json").read_text(encoding="utf-8"))
        return str(data["embedding"]["onnx_variant"])
    except (OSError, ValueError, KeyError, TypeError):
        return "fp32"


# ── Write config & summary ────────────────────────────────────────────


def _flatten_config(d: dict, prefix: str = "") -> dict[str, object]:
    """Flatten nested dict into `"section.key": value` pairs (one level deep
    is enough for this codebase's config shape)."""
    out: dict[str, object] = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(_flatten_config(v, prefix=f"{key}."))
        else:
            out[key] = v
    return out


def _flatten_init_data_keys(init_data: dict) -> set[str]:
    """Flat `section.key` set for every field the wizard actively wrote this
    run — used to exclude them from the Preserved summary."""
    keys: set[str] = set()
    for section, fields in init_data.items():
        if isinstance(fields, dict):
            for k in fields:
                keys.add(f"{section}.{k}")
        else:
            keys.add(section)
    return keys


def _fmt_config_value(v: object) -> str:
    """Render a config value for the summary — keep bools lowercase so they
    match how they appear in config.json.

    The text comes from config.json, so unprintable characters are escaped: in
    a string by :func:`scrub_text`, in a list or dict as JSON escapes.
    ``ensure_ascii=False`` keeps other scripts readable."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, str):
        return scrub_text(v)
    text = json.dumps(v, ensure_ascii=False, default=str)
    return "".join(ch if ch.isprintable() else json.dumps(ch)[1:-1] for ch in text)


def _fmt_config_setting(key: str, v: object) -> str:
    """:func:`_fmt_config_value` for the flat *key*, without the credentials in it,
    as ``mm config show`` prints it."""
    return _fmt_config_value(mask_secrets(v, key))


# Canonical config keys that hold credentials, endpoints, or user-curated
# data the wizard does not ask about. ``--fresh`` MUST preserve these even
# when they're non-default and wizard-untouched, otherwise a single
# `mm init --fresh` would silently wipe API keys, custom endpoints, exclude
# patterns, namespace rules, etc.
#
# Derivation (re-runnable): grep for credential/endpoint/list patterns in
# ``packages/memtomem/src/memtomem/config.py`` (commit 0e61e7d):
#   credentials → ``api_key|secret|token|password|bearer|credential``
#   endpoints   → ``base_url|endpoint|_url|host``
#   user data   → list/dict fields that aren't pure tuning numbers
#
# Maintenance: when adding a new config field that holds credentials,
# endpoints, or user-curated data the wizard doesn't ask about, add it
# here. Verify with ``pytest -k fresh_preserves_user_data_keys``.
_FRESH_PRESERVE_KEYS: frozenset[str] = frozenset(
    {
        # Credentials
        "embedding.api_key",
        "rerank.api_key",
        "llm.api_key",
        "webhook.secret",
        "session_trace.langfuse_public_key",
        "session_trace.langfuse_secret_key",
        # Endpoints
        "embedding.base_url",
        "llm.base_url",
        "webhook.url",
        "webhook.proxy",
        # Without its host, Langfuse sends to its cloud default.
        "session_trace.langfuse_host",
        # Egress policy (wizard doesn't ask; resetting it silences a local receiver)
        "webhook.allow_private_hosts",
        # Write-protection & masking boundaries (resetting silently opens protected paths)
        "indexing.read_only_memory_dirs",
        "indexing.index_masking_manifest_path",
        # User-curated lists / rules (wizard doesn't ask)
        "indexing.exclude_patterns",
        "indexing.project_memory_dirs",
        "indexing.retain_missing_dirs",
        "indexing.supported_extensions",
        "namespace.rules",
        "search.system_namespace_prefixes",
        "webhook.events",
    }
)


def _compute_fresh_drops(
    existing: dict,
    wizard_touched: set[str],
) -> list[tuple[str, object, object]]:
    """Return ``[(flat_key, current_value, default_value), ...]`` for the
    keys ``--fresh`` will remove from ``config.json``.

    A key is a drop candidate iff ALL hold:
      - present in ``Mem2MemConfig.without_environment().model_dump()``
        flat-key set — keys outside this canonical shape are user custom
        extensions and are preserved unconditionally;
      - NOT in ``wizard_touched`` — those get overwritten by ``init_data``
        anyway, no need to drop them first;
      - NOT in :data:`_FRESH_PRESERVE_KEYS` — credentials, endpoints,
        user-curated data are never auto-dropped;
      - current value differs from the built-in default — already-default
        values are no-ops on disk after merge.
    """
    from memtomem.config import Mem2MemConfig

    defaults_flat = _flatten_config(Mem2MemConfig.without_environment().model_dump(mode="json"))
    existing_flat = _flatten_config(existing)
    drops: list[tuple[str, object, object]] = []
    for key, value in existing_flat.items():
        if key not in defaults_flat:
            continue
        if key in wizard_touched:
            continue
        if key in _FRESH_PRESERVE_KEYS:
            continue
        default_val = defaults_flat[key]
        if default_val == value:
            continue
        drops.append((key, value, default_val))
    return drops


def _drop_flat_keys(existing: dict, drops: list[tuple[str, object, object]]) -> None:
    """Remove each flat key from the nested ``existing`` dict, then prune
    parent dicts that become empty."""
    for flat_key, _, _ in drops:
        parts = flat_key.split(".")
        path: list[tuple[dict, str]] = []
        cur: object = existing
        for p in parts[:-1]:
            if not isinstance(cur, dict) or p not in cur:
                cur = None
                break
            path.append((cur, p))
            cur = cur[p]
        if isinstance(cur, dict) and parts[-1] in cur:
            del cur[parts[-1]]
            for parent, key in reversed(path):
                if isinstance(parent[key], dict) and not parent[key]:
                    del parent[key]
                else:
                    break


def _emit_reset_block(
    drops: list[tuple[str, object, object]],
    backup_path: Path | None,
) -> None:
    """Print the ``--fresh`` outcome — which keys were removed from
    ``config.json``, where the backup lives, and the web-UI restart caveat.

    The built-in default is shown for reference, not as the new value.

    With zero drops we still print one informational line so the user knows
    why ``--fresh`` produced no visible change."""
    if not drops:
        click.echo()
        click.secho(
            "  --fresh: no wizard-untouched leftovers to reset.",
            fg="cyan",
        )
        return

    click.echo()
    click.secho(
        "  Removed from config.json (--fresh dropped wizard-untouched leftovers):",
        fg="cyan",
    )
    for key, value, default_val in sorted(drops):
        click.secho(
            f"    [-] {scrub_text(shown_name(key))} = {_fmt_config_setting(key, value)}   "
            f"(built-in default: {_fmt_config_setting(key, default_val)})",
            fg="cyan",
        )
    if backup_path is not None:
        click.echo()
        click.echo(f"  Backup saved to: {scrub_text(str(backup_path))}")
    click.echo()
    click.secho(
        "  [!] If the web UI is running, restart it to pick up the new config.",
        fg="yellow",
    )
    click.secho(
        "      Otherwise a web save may restore the removed values.",
        fg="yellow",
    )


def _emit_preserved_block(
    existing_before: dict,
    written: dict,
    wizard_touched: set[str],
) -> None:
    """Flag values that (a) were already in the previous config, (b) the
    wizard did not touch this run, and (c) differ from the built-in default.

    Silent preservation is the main way Web UI dumps of the full mutable
    config (memory-dirs add/remove, section save, etc.) accumulate non-default
    values the user didn't consciously set. Surfacing them here is the
    cheapest way to close that loop."""
    from memtomem.config import Mem2MemConfig

    defaults_flat = _flatten_config(Mem2MemConfig.without_environment().model_dump(mode="json"))
    before_flat = _flatten_config(existing_before)
    written_flat = _flatten_config(written)

    flagged: list[tuple[str, object, object]] = []
    for key, value in written_flat.items():
        if key in wizard_touched:
            continue
        if key not in before_flat:
            continue
        if before_flat[key] != value:
            continue
        default_val = defaults_flat.get(key)
        if default_val == value:
            continue
        flagged.append((key, value, default_val))

    if not flagged:
        return

    click.echo()
    click.secho(
        "  Preserved from existing config (wizard didn't ask about these):",
        fg="yellow",
    )
    for key, value, default_val in sorted(flagged):
        click.secho(
            f"    [!] {scrub_text(shown_name(key))} = {_fmt_config_setting(key, value)}   "
            f"(built-in default: {_fmt_config_setting(key, default_val)})",
            fg="yellow",
        )
    click.echo()
    click.echo("  If any of these are unexpected, edit ~/.memtomem/config.json")
    click.echo("  and remove the flagged keys.")


def _maybe_offer_embedding_reset(state: dict, *, interactive: bool) -> None:
    """Reconcile an existing DB's embedding metadata with the new config.

    ``mm init`` rewrites ``~/.memtomem/config.json`` but leaves the SQLite DB
    untouched. If a previous install wrote ``chunks_vec`` with a different
    provider / dimension (classically ``provider=none`` → dim=0), the next
    MCP server startup fails fast with ``EmbeddingDimensionMismatchError``.
    Detect the mismatch here and offer to reset so users don't see an opaque
    crash on their first ``mm web`` / MCP launch.

    Interactive: prompt before the destructive reset. The default is yes for a
    model the user named and for a keyword-only store that is getting its first
    vectors, and no when a preset or a menu default chose the model. Non-interactive
    (``--non-interactive`` / piped stdin): print a loud warning pointing at the exact
    recovery command instead of guessing.
    """
    import asyncio

    db_path = Path(state["db_path"]).expanduser()
    if not db_path.exists():
        return

    try:
        asyncio.run(_check_embedding_mismatch(state, interactive=interactive))
    except Exception as exc:
        # The check may have recorded a switch before it failed (closing the
        # store, say): it describes a store this run could not finish with.
        state.pop("_embedding_switch", None)
        state["_active_db_status"] = _ActiveDbStatus("unverified", db_path, None)
        click.secho(
            f"  Warning: could not check DB embedding state ({exc.__class__.__name__}: "
            f"{scrub_text(str(exc))}). Run 'mm embedding-reset --mode status' to verify manually.",
            fg="yellow",
        )


@dataclass(frozen=True)
class _EmbeddingResetTarget:
    """What a reset may stamp for this run, or why it must not run.

    ``reason`` and ``detail`` are user-facing sentences without indentation;
    the caller renders them under its own heading.
    """

    embedding: EmbeddingConfig | None = None
    reason: str | None = None
    detail: str | None = None


def _embedding_reset_target(state: dict) -> _EmbeddingResetTarget:
    """The embedding settings this run's DB will be opened with next.

    ``mm init`` has just written ``config.json`` from *state*, so the effective
    config is the one the MCP server loads on its next start — and it is the
    only source for the policy fields the wizard never prompts for
    (``max_sequence_tokens``, the ONNX variant). Stamping a model default there
    instead would leave the store describing vectors nobody will write (#4077).

    Returns no embedding — with a reason — when that config cannot be trusted:
    the saved file's embedding section was rejected, the effective identity is
    incomplete (whether from a rejected fragment or an empty model for a real
    provider), or the effective config names an identity the wizard did not
    save (including whitespace-padded provider overrides that
    :func:`~memtomem.embedding.factory.create_embedder` rejects). Guessing
    either way would restamp the store with a policy the next open disagrees
    with, which is the failure this reconciliation exists to remove.
    """
    from memtomem.config_signature import build_fresh_config
    from memtomem.embedding.identity import (
        embedding_identity_complete,
        embedding_identity_label,
        same_embedding_model,
    )
    from memtomem.errors import ConfigError

    chosen = EmbeddingConfig(
        provider=state["provider"],
        model=state["model"],
        dimension=state["dimension"],
    )
    # Same loader as the server and ``mm embedding-reset``: defaults (+ env),
    # then ``config.d``, then ``config.json``. ``migrate=False`` because
    # ``mm init`` has just written that file itself, and the tolerant override
    # mode because a rejected section is reported through ``load_diagnostics``
    # below rather than as an exception.
    try:
        cfg = build_fresh_config(migrate=False, strict_overrides=False, quiet=True)
    except (ConfigError, OSError, ValueError) as exc:
        return _EmbeddingResetTarget(
            reason="the saved configuration could not be loaded, so the policy it will "
            "open this database with is unknown.",
            detail=f"{type(exc).__name__}: {exc}",
        )
    rejected = [entry for entry in cfg.load_diagnostics if entry.section == "embedding"]
    effective = cfg.embedding
    saved_rejected = next((entry for entry in rejected if entry.layer == "config.json"), None)
    if saved_rejected is not None:
        return _EmbeddingResetTarget(
            reason=(
                "the saved configuration rejects its own embedding section, so what "
                "opens this database next is not what this run saved."
            ),
            detail=f"{saved_rejected.path} ({saved_rejected.layer}): {saved_rejected.error}",
        )
    rejected_indexing = next(
        (
            entry
            for entry in cfg.load_diagnostics
            if entry.section == "indexing" and entry.layer == "config.json"
        ),
        None,
    )
    if rejected_indexing is not None:
        return _EmbeddingResetTarget(
            reason=(
                "the saved configuration rejects its own indexing section, so the "
                "chunk budget for this database is invalid."
            ),
            detail=f"{rejected_indexing.path} ({rejected_indexing.layer}): {rejected_indexing.error}",
        )
    try:
        _validate_runtime_embedding_and_budget(cfg)
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        return _EmbeddingResetTarget(
            reason=(
                "the effective configuration has an incompatible chunk budget or ONNX "
                "artifact, so this database cannot be reset safely."
            ),
            detail=f"{type(exc).__name__}: {exc}",
        )
    if not embedding_identity_complete(effective.provider, effective.model):
        if rejected:
            entry = rejected[0]
            return _EmbeddingResetTarget(
                reason=(
                    "a rejected config fragment left the effective embedding identity "
                    "incomplete, so what opens this database next is unknown."
                ),
                detail=f"{entry.path} ({entry.layer}): {entry.error}",
            )
        return _EmbeddingResetTarget(
            reason=(
                "the effective embedding identity is incomplete, so what opens this "
                "database next cannot be stamped safely."
            ),
            detail=(
                f"in effect: {embedding_identity_label(effective.provider, effective.model)} "
                f"({effective.dimension}d, max_sequence_tokens={effective.max_sequence_tokens})"
            ),
        )
    if (
        (effective.provider or "").lower() != (chosen.provider or "").lower()
        or (effective.provider or "") != (effective.provider or "").strip()
        or not same_embedding_model(
            effective.provider, effective.model, chosen.provider, chosen.model
        )
        or effective.dimension != chosen.dimension
    ):
        return _EmbeddingResetTarget(
            reason="the config that opens this database next names a different embedding "
            "identity than this run saved, so a reset would stamp a policy nothing uses.",
            detail=(
                f"in effect: {effective.provider}/{effective.model} "
                f"({effective.dimension}d, max_sequence_tokens={effective.max_sequence_tokens})"
            ),
        )
    return _EmbeddingResetTarget(embedding=effective)


def _warn_embedding_reset_skipped(state: dict, target: _EmbeddingResetTarget) -> None:
    """Say why the DB was left alone instead of restamping it on a guess."""
    click.echo()
    click.secho(
        "  Existing DB left untouched — the embedding config disagrees with this run:",
        fg="yellow",
        bold=True,
    )
    # The detail quotes the config files and the environment.
    saved = f"{state['provider']}/{state['model']} ({state['dimension']}d)"
    click.echo(
        f"    {'Config files' if state.get('_model_kept') else 'Wizard saved'}: {scrub_text(saved)}"
    )
    click.echo(f"    Why:          {target.reason}")
    click.echo(f"    Detail:       {scrub_text(str(target.detail))}")
    click.echo()
    click.echo(
        "  Fix the embedding section in ~/.memtomem/config.json (or the overriding "
        "MEMTOMEM_EMBEDDING__* variable),"
    )
    click.echo("  then run 'mm embedding-reset --mode status'.")


@dataclass(frozen=True)
class _EmbeddingSwitch:
    """What a diagnosed embedding mismatch still needs when ``mm init`` ends.

    ``reset_done`` is whether this run reset the vector index. ``reembed`` is
    whether the chunks the store already holds need vectors under the new
    config: the target is a dense provider and the store may hold chunks. A
    plain ``mm index`` matches those chunks by content hash and writes no
    vectors, so the summary names ``mm index --force`` for them (#3932).
    """

    reset_done: bool
    reembed: bool


@dataclass(frozen=True)
class _ActiveDbStatus:
    """Whether the active database still matches the store ``mm init`` checked."""

    status: Literal["checked", "changed", "unverified"]
    checked_db: Path
    active_db: Path | None = None


def _recheck_active_db(checked_db: Path) -> tuple[bool, Path | None]:
    """Read the active database path again after a reset prompt.

    Returns ``(matches_checked, active_db)``. config.json is read once and the
    effective config is built from that read (``_override_snapshot``), so the
    path checked is the one the file named, not whatever a second, tolerant
    read of it fell back to. ``active_db`` is ``None`` when it cannot be
    verified: config.json absent or unreadable, not a JSON object, a
    ``storage`` value that is not an object, a ``storage`` section or whole
    file (section ``None``) the loader rejected in config.json or a
    ``config.d`` fragment (it then falls back to another path), a target that
    is not a file path, or a path that cannot be expanded.
    """
    from memtomem._store_identity import is_non_file_target
    from memtomem.config import _ConfigFileSnapshot, _override_path
    from memtomem.config_signature import _build_config
    from memtomem.errors import ConfigError

    raw = _config_file_bytes(_override_path)
    if not isinstance(raw, bytes):
        return False, None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, None
    if not isinstance(data, dict) or not isinstance(data.get("storage", {}), dict):
        return False, None
    try:
        cfg = _build_config(
            quiet=True,
            validate_profile=False,
            _override_snapshot=_ConfigFileSnapshot(_override_path(), data=data),
        )
        active_db = cfg.storage.sqlite_path.expanduser()
    except (ConfigError, OSError, RuntimeError, ValueError):
        return False, None
    if any(d.section in (None, "storage") for d in cfg.load_diagnostics) or is_non_file_target(
        active_db
    ):
        return False, None
    return str(active_db.absolute()) == str(checked_db.absolute()), active_db


def _active_db_status(checked_db: Path) -> _ActiveDbStatus:
    """Classify the current active database relative to *checked_db*."""
    matches_active, active_db = _recheck_active_db(checked_db)
    if matches_active:
        return _ActiveDbStatus("checked", checked_db, active_db)
    if active_db is not None:
        return _ActiveDbStatus("changed", checked_db, active_db)
    return _ActiveDbStatus("unverified", checked_db, None)


#: A path a shell reads as one word without quotes. ``cmd.exe`` does not take
#: the single quotes :func:`_hint_quote` adds, so an ordinary Windows path is
#: left without them.
_PLAIN_SHELL_PATH = re.compile(r"[\w:./~+@=,\\-]+" if os.name == "nt" else r"[\w:./~+@=,-]+")


def _index_path_arg(path: Path | str) -> str:
    """*path* as the argument of an ``mm index`` command to copy.

    Quoted only when needed. ``~`` does not expand inside quotes, so a quoted
    path is written out in full.
    """
    text = str(path)
    if _PLAIN_SHELL_PATH.fullmatch(text) and not text.startswith("-"):
        return text
    quoted = _hint_quote(Path(text).expanduser())
    return f"-- {quoted}" if text.startswith("-") else quoted


def _shown_db_path(path: Path) -> str:
    """*path* as reset advice prints it: absolute, through :func:`scrub_text`."""
    return scrub_text(str(path.absolute()))


def _emit_reset_followup_advice(
    state: dict,
    *,
    result: _ActiveDbStatus,
    reset_summary: str | None,
) -> None:
    """Print post-prompt reset or skip advice for *result*."""
    checked_db = result.checked_db
    active_db = result.active_db
    # Absolute, so the advice names one file whichever directory it is read
    # from (a relative storage.sqlite_path resolves against each command's own
    # working directory), and scrubbed, since config.json supplies the text.
    shown_checked = _shown_db_path(checked_db)
    shown_active = _shown_db_path(active_db) if active_db is not None else None
    if result.status == "checked":
        if reset_summary is not None:
            force_cmd = _cli_command(state, "index --force <path>")
            plain_cmd = _cli_command(state, "index")
            click.secho(
                f"  Vector index reset to {reset_summary} for {shown_checked}. "
                f"Run '{force_cmd}' while {shown_checked} is the active database to "
                f"re-embed — a plain '{plain_cmd}' matches the surviving chunks by "
                "content hash and writes no vectors.",
                fg="green",
            )
            return
        apply_cmd = _cli_command(state, "embedding-reset --mode apply-current")
        click.secho(
            f"  Skipped. Run '{apply_cmd}' while {shown_checked} is the active "
            "database to resolve it later.",
            fg="yellow",
        )
        return

    status_cmd = _cli_command(state, "embedding-reset --mode status")
    if reset_summary is not None:
        if active_db is not None:
            click.secho(
                f"  Vector index reset to {reset_summary} for {shown_checked}, but the "
                f"active database changed to {shown_active} while waiting.",
                fg="yellow",
            )
            click.secho(
                f"  Re-indexing now would target {shown_active} instead of {shown_checked}. "
                f"Run '{status_cmd}' to check {shown_active}, or point "
                f"storage.sqlite_path back to {shown_checked} before re-embedding it.",
                fg="yellow",
            )
            return
        click.secho(
            f"  Vector index reset to {reset_summary} for {shown_checked}, but the "
            "active database could not be verified from the current configuration.",
            fg="yellow",
        )
        click.secho(
            f"  Run '{status_cmd}' after checking your configuration before "
            f"re-embedding {shown_checked}.",
            fg="yellow",
        )
        return

    if active_db is not None:
        click.secho(
            f"  Skipped. Checked {shown_checked}, but the active database changed to "
            f"{shown_active} while waiting. Run '{status_cmd}' to check {shown_active} "
            "instead of resetting it.",
            fg="yellow",
        )
        return
    click.secho(
        f"  Skipped. Checked {shown_checked}, but the active database could not be "
        "verified from the current configuration. "
        f"Run '{status_cmd}' after checking your configuration.",
        fg="yellow",
    )


def _echo_reset_followup(
    state: dict,
    *,
    checked_db: Path,
    reset_summary: str | None,
) -> _ActiveDbStatus:
    """Verify the active database once after a prompt, record it, and print advice."""
    result = _active_db_status(checked_db)
    state["_active_db_status"] = result
    _emit_reset_followup_advice(state, result=result, reset_summary=reset_summary)
    return result


async def _check_embedding_mismatch(state: dict, *, interactive: bool) -> None:
    from memtomem.config import StorageConfig, embedding_policy_fingerprint
    from memtomem.embedding.identity import (
        embedding_reset_cost,
        embedding_reset_counts,
        store_has_nothing_to_reset,
    )
    from memtomem.storage.sqlite_backend import SqliteBackend

    target = _embedding_reset_target(state)
    if target.embedding is None:
        _warn_embedding_reset_skipped(state, target)
        return
    embedding = target.embedding
    policy_fingerprint = embedding_policy_fingerprint(embedding)
    checked_db = Path(state["db_path"]).expanduser()
    storage_cfg = StorageConfig(sqlite_path=checked_db)
    # Opened *without* the configured policy on purpose: ``create_tables``
    # backfills a missing policy row from a configured fingerprint (#2619), and
    # this pass only diagnoses. Writing the new policy into the old store before
    # the user confirms would hand it vectors it does not hold. The policy is
    # compared below from the recorded row instead.
    storage = SqliteBackend(
        storage_cfg,
        dimension=embedding.dimension,
        embedding_provider=embedding.provider,
        embedding_model=embedding.model,
        strict_dim_check=False,
        fts_tokenizer=state.get("tokenizer") or "unicode61",
    )
    await storage.initialize()
    try:
        mismatch = getattr(storage, "embedding_mismatch", None)
        stored = storage.stored_embedding_info
        stored_policy = stored["policy_fingerprint"]
        # An absent row is unknown, not a mismatch (#2619): the store never
        # recorded a policy, and only a reset can record one.
        policy_mismatch = stored_policy is not None and stored_policy != policy_fingerprint
        if mismatch is None and not policy_mismatch:
            return

        chunks, vectors = await embedding_reset_counts(storage)
        if state.get("_model_fallback") and vectors == 0:
            # Keyword search was chosen for the user, and this deletes nothing.
            await storage.reset_embedding_meta(
                dimension=embedding.dimension,
                provider=embedding.provider,
                model=embedding.model,
                policy_fingerprint=policy_fingerprint,
                max_sequence_tokens=embedding.max_sequence_tokens,
            )
            return

        shown_stored = mismatch["stored"] if mismatch else stored
        # Both identities are text from outside: the store's rows and the config.
        stored_label = (
            f"{shown_stored['provider']}/{shown_stored['model']} ({shown_stored['dimension']}d)"
        )
        new_label = scrub_text(f"{embedding.provider}/{embedding.model} ({embedding.dimension}d)")
        click.echo()
        click.secho("  Existing DB detected — embedding mismatch:", fg="yellow", bold=True)
        click.echo(f"    DB stored:  {scrub_text(stored_label)}")
        click.echo(f"    New config: {new_label}")
        if policy_mismatch:
            # The identity lines can be identical here, so name what differs:
            # same model, different vector space (a cap or profile change).
            click.echo(
                f"    DB policy:  {scrub_text(str(stored_policy))} "
                f"(max_sequence_tokens={stored['max_sequence_tokens']})"
            )
            click.echo(
                f"    New policy: {policy_fingerprint} "
                f"(max_sequence_tokens={embedding.max_sequence_tokens})"
            )
        click.echo()
        click.echo("  Until this is resolved, the MCP server runs in degraded mode: search uses")
        click.echo(
            "  keywords only, and adding, editing, indexing or importing memories is refused."
        )
        store_is_empty = store_has_nothing_to_reset(chunks, vectors)
        if store_is_empty:
            click.echo("  This store holds no chunks or vectors, so a reset deletes nothing.")
        elif chunks is not None:
            click.echo(f"  {embedding_reset_cost(chunks, vectors)}")
        # An unknown chunk count is not read as "nothing to re-embed".
        reembed = embedding.dimension > 0 and (chunks is None or chunks > 0)

        if not interactive:
            apply_cmd = _cli_command(state, "embedding-reset --mode apply-current")
            click.secho(
                f"  Run '{apply_cmd}' while {_shown_db_path(checked_db)} is the active "
                "database to recreate its vector index with the new dimension.",
                fg="yellow",
            )
            state["_embedding_switch"] = _EmbeddingSwitch(reset_done=False, reembed=reembed)
            return

        click.echo()
        if click.confirm(
            "  Reset the vector index now?"
            if store_is_empty
            else "  Delete all stored vectors and reset the vector index now?",
            # Enter deletes vectors only for a model the user named. A keyword-only
            # store has no vector table, so nothing can add one while this waits.
            # The count is for a store whose recorded dimension is wrong.
            default=bool(state.get("_model_named"))
            or (shown_stored["dimension"] == 0 and vectors == 0),
        ):
            # Same stamp as ``mm embedding-reset --mode apply-current``: both
            # identity and policy come from the validated effective config, so
            # the rows and the vectors a later ``mm index --force`` writes agree.
            await storage.reset_embedding_meta(
                dimension=embedding.dimension,
                provider=embedding.provider,
                model=embedding.model,
                policy_fingerprint=policy_fingerprint,
                max_sequence_tokens=embedding.max_sequence_tokens,
            )
            _echo_reset_followup(
                state,
                checked_db=checked_db,
                reset_summary=new_label,
            )
            # A reset that leaves nothing to re-embed (a keyword-only target,
            # or a store without chunks) is finished: ordinary next steps.
            if reembed:
                state["_embedding_switch"] = _EmbeddingSwitch(reset_done=True, reembed=True)
        else:
            _echo_reset_followup(
                state,
                checked_db=checked_db,
                reset_summary=None,
            )
            state["_embedding_switch"] = _EmbeddingSwitch(reset_done=False, reembed=reembed)
    finally:
        await storage.close()


def _previous_fts_target() -> tuple[str, str] | None:
    """Snapshot the active database and tokenizer before init replaces config.json."""
    from memtomem.config_signature import build_fresh_config

    try:
        # Strict reading distinguishes a broken file from a real unicode61 setting.
        cfg = build_fresh_config(migrate=False, quiet=True, validate_profile=False)
        return str(cfg.storage.sqlite_path.expanduser()), cfg.search.tokenizer
    except Exception:
        # The wizard can repair a broken configuration. An existing index then
        # needs rebuilding because its previous tokenizer is unknown.
        return None


#: ``_config_file_bytes`` result for a config file that exists but cannot be read.
_UNREADABLE = object()


def _config_file_bytes(path_of: Callable[[], Path]) -> bytes | object | None:
    """config.json's raw bytes, ``None`` when absent, :data:`_UNREADABLE` on error."""
    try:
        return path_of().read_bytes()
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError):
        return _UNREADABLE


def _echo_rebuild_after_check(state: dict) -> None:
    """Name the command that rebuilds a skipped keyword index, after the checks.

    Running init again is no substitute: once the tokenizer is saved it sees no
    change, and then rebuilds only when the store's record shows a mismatch,
    which a store from before the record does not have.
    ``config show`` comes first because the status command opens the database,
    and creates it if it is missing.
    """
    show = _cli_command(state, "config show")
    status_cmd = _cli_command(state, "embedding-reset --mode status")
    retry = _cli_command(state, f"config set search.tokenizer {state['tokenizer']}")
    click.secho(
        f"  Run '{show}' first. When storage.sqlite_path names the intended database, run "
        f"'{status_cmd}'. If that reports no mismatch, run '{retry}' to rebuild its keyword "
        "index.",
        fg="yellow",
    )


def _recorded_fts_tokenizers(db_path: Path) -> frozenset[str] | None:
    """The tokenizers the store records for its keyword index, as the store reads them.

    Read-only and best effort: any failure is ``None``, which never causes a
    rebuild.
    """
    from memtomem.storage.fts_tokenizer_record import read_fts_tokenizers
    from memtomem.storage.sqlite_helpers import sqlite_file_uri

    try:
        with closing(sqlite3.connect(sqlite_file_uri(db_path, mode="ro"), uri=True)) as db:
            return read_fts_tokenizers(db)
    except (sqlite3.Error, OSError):
        return None


def _tokenizer_loads(name: str) -> bool:
    """Whether this process can tokenize with *name*, settled by loading it.

    An installed Kiwi can fail to import, and also while it loads its model.
    """
    from memtomem.storage.fts_tokenizer import usable_tokenizer

    try:
        return usable_tokenizer(name) == name
    except Exception:  # noqa: BLE001 — whatever Kiwi raises, init has saved and goes on
        return False


def _reconcile_indexes(state: dict, before: tuple[str, str] | None) -> None:
    """Reconcile vectors first, then rebuild the keyword index search will read."""
    from memtomem._store_identity import is_non_file_target
    from memtomem.cli.config_cmd import _fresh_effective_config, _rebuild_fts
    from memtomem.config import _override_path
    from memtomem.errors import ConfigError, EmbeddingDimensionMismatchError
    from memtomem.storage.fts_tokenizer import tokenizer_identity
    from memtomem.storage.fts_tokenizer_record import compare_fts_tokenizers

    # The rebuild below acts on this snapshot after the vector-reset prompt,
    # which can stay open indefinitely. Another process (``mm config set``, the
    # web UI) may save config.json meanwhile and rebuild the index itself, so
    # the file's bytes are captured before the snapshot is taken and compared
    # before the rebuild (#4117).
    checked_db = Path(state["db_path"])
    config_before = _config_file_bytes(_override_path)
    if config_before is None or config_before is _UNREADABLE:
        # config.json vanished or became unreadable right after init saved it
        # (#4315). The tolerant load would answer with the default database, so
        # decide here that nothing below acts on it or names it.
        state.pop("_active_db_tokenizer", None)
        state["_active_db_status"] = _ActiveDbStatus("unverified", checked_db, None)
        # As typed when it is no file (``:memory:``) or cannot be expanded.
        exists, shown_saved = False, scrub_text(state["db_path"])
        try:
            saved_db = checked_db.expanduser()
            if not is_non_file_target(saved_db):
                shown_saved = _shown_db_path(saved_db)
                exists = saved_db.exists()
        except (OSError, RuntimeError, ValueError):
            saved_db = checked_db
        click.secho(
            "  config.json is missing or unreadable after init saved it, so the active "
            "database was not checked. Restore it first, with storage.sqlite_path set to "
            f"{shown_saved}.",
            fg="yellow",
        )
        if exists and before != (str(saved_db), state["tokenizer"]):
            click.secho(
                "  The keyword (FTS) index was not rebuilt. Keyword search may miss notes "
                "until it is.",
                fg="yellow",
            )
            _echo_rebuild_after_check(state)
        return

    try:
        # Raises RuntimeError for a ``~user`` that does not exist.
        checked_db = checked_db.expanduser()
        cfg = _fresh_effective_config()
        db_path = cfg.storage.sqlite_path.expanduser()
        exists = db_path.exists()
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        state.pop("_active_db_tokenizer", None)
        state["_active_db_status"] = _ActiveDbStatus("unverified", checked_db, None)
        click.secho(
            f"  Could not verify the saved index settings ({type(exc).__name__}). "
            "Check the configuration before rebuilding the keyword index.",
            fg="yellow",
        )
        return

    if any(d.section in (None, "storage") for d in cfg.load_diagnostics) or is_non_file_target(
        db_path
    ):
        state.pop("_active_db_tokenizer", None)
        state["_active_db_status"] = _ActiveDbStatus("unverified", checked_db, None)
        click.secho(
            "  Could not verify the active database from the current configuration. "
            "Fix the configuration before rebuilding the keyword index.",
            fg="yellow",
        )
        if before != (str(checked_db), state["tokenizer"]):
            _echo_rebuild_after_check(state)
        return

    # An environment override can select a different store. Never offer to
    # reset one database and print recovery commands that would reset another.
    checked_wizard_db = str(db_path.absolute()) == str(checked_db.absolute())
    if checked_wizard_db:
        state["_active_db_status"] = _ActiveDbStatus("checked", checked_db, db_path)
        _maybe_offer_embedding_reset(state, interactive=not state["non_interactive"])
    else:
        state["_active_db_status"] = _ActiveDbStatus("changed", checked_db, db_path)
        status_cmd = _cli_command(state, "embedding-reset --mode status")
        click.secho(
            "  The active database differs from the saved path. Skipping the wizard's "
            f"vector reset. Run '{status_cmd}' to check the active store.",
            fg="yellow",
        )

    active_status: _ActiveDbStatus = state["_active_db_status"]
    effective = cfg.search.tokenizer
    if not exists:
        state.pop("_active_db_tokenizer", None)
        return

    # Reset-check failures while waiting: the target is no longer known.
    active_db_lost = active_status.status == "unverified" or (
        checked_wizard_db and active_status.status != "checked"
    )
    # With the same settings as before this run, only the store can say that an
    # earlier rebuild was skipped or failed, or that another process wrote with
    # another tokenizer (#3404). Read, and the tokenizer loaded, before
    # config_after, so the comparison below covers the time both take.
    unchanged = before == (str(db_path), effective)
    recorded = _recorded_fts_tokenizers(db_path) if unchanged and not active_db_lost else None
    # Loaded before the comparison: only the loaded analyser knows its version,
    # and the installed package can already be another one (#4602).
    can_rebuild = bool(recorded) and _tokenizer_loads(effective)
    identity = tokenizer_identity(effective)
    known_stale = compare_fts_tokenizers(recorded, identity) == "mismatch"

    config_after = _config_file_bytes(_override_path)
    config_changed = _UNREADABLE in (config_before, config_after) or config_after != config_before
    # active_db_lost also catches config.d edits/breakage while waiting:
    # config_changed only inspects config.json, so an unusable or redirected
    # config.d fragment leaves config_changed False even though cfg is stale.
    if config_changed or active_db_lost:
        # Another process changed or broke config.json while init waited, so do
        # not emit a ``config set search.tokenizer`` uvx hint that would
        # overwrite it; fall back to the plain reinstall hint (#4305).
        state.pop("_active_db_tokenizer", None)
    else:
        state["_active_db_tokenizer"] = effective
    if unchanged:
        if config_changed or recorded is None or not known_stale:
            return
        written = " and ".join(sorted(recorded))
        if not can_rebuild:
            # A rebuild here would replace kiwipiepy rows with fallback rows.
            click.secho(
                f"  The keyword (FTS) index was not rebuilt. It was written with {written}, and "
                f"{effective} cannot be loaded here. Run init again once it can.",
                fg="yellow",
            )
            return
        click.echo(f"  The keyword (FTS) index was written with {written}; search uses {identity}.")

    if config_changed:
        retry = _cli_command(state, f"config set search.tokenizer {state['tokenizer']}")
        show = _cli_command(state, "config show")
        click.secho(
            "  The configuration changed while init was waiting, so the keyword (FTS) "
            "index was not rebuilt. Keyword search may miss notes until it is.",
            fg="yellow",
        )
        # The retry loads config.json tolerantly and rebuilds the store it names:
        # after a deleted or damaged file that is the default database, which
        # this skip just protected. Have the user check the file first.
        click.secho(
            f"  Before rebuilding, run '{show}' and check that storage.sqlite_path "
            f"still names {_shown_db_path(db_path)}. If config.json was deleted or damaged "
            "meanwhile, restore it first: the rebuild acts on whichever database it names.",
            fg="yellow",
        )
        click.secho(
            f"  Then run '{retry}' to rebuild it for the tokenizer this run selected, "
            f"or the same command with the tokenizer '{show}' reports to keep that one.",
            fg="yellow",
        )
        return

    if active_db_lost:
        if active_status.status == "changed" and active_status.active_db is not None:
            shown_active = _shown_db_path(active_status.active_db)
            click.secho(
                f"  The active database changed to {shown_active} while waiting, so the "
                "keyword (FTS) index was not rebuilt. Keyword search may miss notes until it is.",
                fg="yellow",
            )
        else:
            click.secho(
                "  The active database could not be verified from the current configuration, so "
                "the keyword (FTS) index was not rebuilt. Keyword search may miss notes until it "
                "is. Fix the configuration first.",
                fg="yellow",
            )
        _echo_rebuild_after_check(state)
        return

    if before is None:
        click.echo(
            f"  Search tokenizer: unknown (the previous config was unreadable) -> {effective}."
        )
    click.echo("  Rebuilding the keyword (FTS) index for the active database...")
    try:
        _rebuild_fts(
            cfg,
            requested=state["tokenizer"],
            effective=effective,
            during_init=True,
            retry_command=_cli_command(state, f"config set search.tokenizer {state['tokenizer']}"),
            fallback_step=_fts_fallback_recovery_step(state, effective),
        )
    except EmbeddingDimensionMismatchError:
        # A populated zero-dimensional store cannot open under a dense provider.
        # Other mismatches (including a switch to Minimal) still allow BM25.
        click.secho(
            "  The configuration is saved, but the keyword (FTS) index was not rebuilt. "
            "The active database has dimension 0 and needs an embedding reset before "
            "it can open with this provider. Keyword search may miss notes. Run in order:",
            fg="yellow",
        )
        # The summary points at this list instead of numbering the reset twice.
        state["_fts_recovery_listed"] = True
        click.secho(
            f"      1. {_cli_command(state, 'embedding-reset --mode apply-current')}",
            fg="yellow",
        )
        saved = state["tokenizer"]
        click.secho(
            f"      2. {_cli_command(state, f'config set search.tokenizer {saved}')}",
            fg="yellow",
        )
        if saved != effective:
            click.secho(
                "      "
                + _tokenizer_override_note(
                    saved,
                    effective,
                    is_uvx=_extra_hint_target(state) == "uvx",
                    action="Step 2",
                ),
                fg="yellow",
            )


# Canonical hint prefix. ``_extra_hint_target`` picks the environment and
# ``_extra_install_hint`` maps it to a recovery: a source checkout syncs its root
# and a project edits its memtomem requirement, so the extras land in the
# ``.venv`` that ``uv run mm`` will use; a ``uvx`` run's environment is
# ephemeral, so its hint is a ``uvx`` re-invocation (``_uvx_extra_prefix``);
# everything else (``uv tool install`` / PyPI) stays on the tool-env reinstall
# path that the global ``mm`` binary relies on.
_EXTRA_INSTALL_HINT_PREFIX: str = 'uv tool install --reinstall "memtomem'

# Both checkout recoveries name the directory to run in rather than put it inside a
# command: no one quoting survives every shell a user pastes into (POSIX, ``cmd``,
# PowerShell), and a path is the user's own text.
#
# A project that depends on memtomem may hold it in an optional extra or a non-default
# dependency group, which plain ``uv sync`` leaves out, and an exact sync removes
# whatever the options it is not given installed. So the project's usual command with
# all its options, run from its root: detection walks past a nested ``pyproject.toml``
# that does not depend on memtomem, where ``uv sync`` would sync that one instead.
_PROJECT_SYNC: str = "run the project's usual uv sync, with all its options,"


# Probe snippet for extras presence in a foreign Python. ``find_spec`` is
# cheaper than ``__import__`` and matches ``_check_extras``'s
# historical semantic.
_PROBE_EXTRAS_CODE: str = (
    "import json, importlib.util as u; "
    "print(json.dumps([n for n in "
    "['fastembed','fastapi','uvicorn','ollama','openai','kiwipiepy'] "
    "if u.find_spec(n) is not None]))"
)

# Two-axis threshold for the wizard's opt-in initial-index seed. Only when
# BOTH axes are under the ceiling does the wizard prompt to seed inline;
# otherwise it falls back to a hint ("use `mm web` Reindex or run
# `mm index <dir>`"). AND-semantics err on the side of skip — the downside
# of a missed auto-seed is one extra command the user types; the downside
# of a mis-sized auto-seed is the PR #295 failure mode (CPU-bound embedder
# blocks the wizard for minutes on first invocation, user thinks it hung).
#
# Baseline 64 KB was derived from bge-m3 (1024d ONNX) on CPU: ~1 byte/0.3 tokens
# × ~1 ms/token ≈ 20 seconds worst case, well under the 30 s wizard attention
# budget. It stays as the ceiling for the smaller 384d multilingual-e5-small
# default rather than being re-derived. 10 files / 64 KB also matches a
# "fresh ~/memories with a few seed memos" shape — the dominant wizard
# workflow — without catching "moved my Obsidian vault" installs.
_SEED_MAX_FILES: int = 10
_SEED_MAX_BYTES: int = 64 * 1024


def _workspace_python(state: dict) -> Path | None:
    """Return ``<workspace_venv_path>/bin/python`` (``Scripts/python.exe``)
    if it exists, else ``None``. An interpreter whose existence cannot be
    told is returned too, so the probe fails on it and the extras are
    reported as not checked rather than the environment as unsynced.

    This is the reconcile hook between the cwd-filesystem axis
    (:attr:`RuntimeProfile.cwd_install_type`) and the runtime-interpreter axis
    (:attr:`RuntimeProfile.runtime_interpreter`) — the Phase 1 fix for issue
    #360. When the user runs ``mm init`` from a source/project checkout via
    a global ``mm`` binary (``uv tool install``), the wizard's own interpreter
    is the tool env (which may lack ``[all]``), but ``Next steps`` prints
    ``uv run mm`` which will use the workspace venv. Probing the workspace
    venv here avoids warning the user to reinstall the tool env when the
    workspace already has the extras.

    Phase 3 (#363): reads ``workspace_venv_path`` from :class:`RuntimeProfile`
    so the source/project axis lives in one struct."""
    profile = state["_profile"]
    if profile.workspace_venv_path is None:
        return None
    bindir, scripts = _venv_interpreter_dirs(profile.workspace_venv_path)
    posix, windows = bindir / "python", scripts / "python.exe"
    # This platform's layout first: a stale entry in the other one must not
    # win over it, and only a native interpreter that is absent lets the
    # other layout answer.
    for py in (windows, posix) if sys.platform == "win32" else (posix, windows):
        try:
            if _path_exists(py):
                return py
        except OSError:
            return py
    return None


def _probe_workspace_extras(py: Path) -> set[str] | None:
    """Ask a foreign Python which of ``fastembed`` / ``fastapi`` / ``uvicorn``
    are importable. Returns the importable subset, or ``None`` on subprocess
    failure (a binary that is missing or cannot run, timeout, non-zero rc, bad
    JSON). ``None`` means unknown: :func:`_check_extras` reports the extras as
    not checked, and :func:`_onnx_preset_will_work` counts them as missing."""
    try:
        # Bytes: with ``text=True`` an undecodable byte raises on POSIX and,
        # on Windows, leaves ``stdout`` as ``None`` (decoded in a reader thread).
        # ``-P``: without it ``-c`` puts the current directory first on
        # ``sys.path``, which the ``memtomem-server`` console script does not,
        # so a ``fastembed.py`` there would pass for the extra. Not ``-I``:
        # the server inherits ``PYTHONPATH`` and user site-packages from the
        # environment it is launched in, and a package it can import from
        # there is one the config can use. memtomem needs 3.12+, which has
        # ``-P``; an older Python rejects it and the extras read as not checked.
        result = subprocess.run(
            [str(py), "-P", "-c", _PROBE_EXTRAS_CODE], capture_output=True, timeout=5
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        parsed = json.loads(result.stdout.decode("utf-8").strip())
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(parsed, list) or not all(isinstance(name, str) for name in parsed):
        return None
    return set(parsed)


def _inproc_have_extras() -> tuple[bool, bool]:
    """Return ``(have_fastembed, have_web)`` via :func:`_have_module` /
    :func:`memtomem.cli.web._missing_web_deps`. Used only when not a
    source/project install: a checkout's environment is probed, never this one.

    Phase 3 (#363): both call sites now use ``find_spec`` semantics under
    the hood — ``_have_module`` directly, and ``_missing_web_deps`` after
    its own migration in this PR. Routing the web check through
    ``_missing_web_deps`` keeps it as the single seam ``mm web`` and the
    wizard agree on for the web-extra question (and preserves the existing
    monkeypatch surface tests rely on)."""
    from memtomem.cli.web import _missing_web_deps

    return (_have_module("fastembed"), _missing_web_deps() is None)


def _onnx_preset_will_work(state: dict) -> bool:
    """True only when the ``onnx`` extra is known to be importable where memtomem will run.

    Decides what pressing Enter at the preset picker selects, so unknown counts as
    missing: a workspace whose interpreter is absent or cannot be probed answers
    ``False``, where :func:`_check_extras` reports the extras as not checked."""
    profile = state.get("_profile")
    if profile is None or profile.cwd_install_type not in ("source", "project"):
        return _have_module("fastembed")
    workspace_python = _workspace_python(state)
    if workspace_python is None:
        return False
    importable = _probe_workspace_extras(workspace_python)
    return importable is not None and "fastembed" in importable


def _inline_extra_installed(state: dict, module: str) -> bool | None:
    """Whether ``module`` is installed where memtomem will run, for a wizard step's
    inline message; ``None`` when that could not be checked.

    A source or project checkout runs memtomem in its own environment, so unless the
    wizard is already running there, that environment's interpreter is probed, the one
    :func:`_check_extras` probes. An environment with no interpreter yet has nothing
    installed, so the answer is ``False``. Everywhere else the module is imported here,
    which also catches a package that is found but fails to import."""
    profile = state.get("_profile")
    if (
        profile is None
        or profile.cwd_install_type not in ("source", "project")
        or profile.runtime_matches_workspace
    ):
        try:
            importlib.import_module(module)
        except ImportError:
            return False
        return True
    if profile.workspace_env_error is not None:
        return None
    workspace_python = _workspace_python(state)
    if workspace_python is None:
        return False
    importable = _probe_workspace_extras(workspace_python)
    return None if importable is None else module in importable


def _workspace_needs_sync(state: dict) -> bool:
    """True iff source/project install detected and the environment uv names is
    not there — a fresh clone / fresh worktree. The summary shows an
    environment-not-found sync line in this case (after the extras the config and Next steps
    need, for a project, and for a source checkout whose root does not show them
    requested) instead of a missing-extras warning that would have probed the
    wrong interpreter. False when uv could not name the environment: nothing
    says it is absent. False without a ``_profile``, which is a local install.

    ``mm init --non-interactive`` writes the config in this case rather than
    refuse it, so that "init, then sync" scripts run (#3523). Only a path that
    is not there counts (:func:`_runtime_profile` records anything else that is
    not a directory as an error): an environment directory that exists without
    an interpreter is not, so :func:`_check_extras` reports its extras as not
    checked and the scripted run refuses a required one."""
    profile = state.get("_profile")
    if (
        profile is None
        or profile.cwd_install_type == "pypi"
        or profile.workspace_env_error is not None
    ):
        return False
    return profile.workspace_venv_path is None


def _extra_hint_target(state: dict | None) -> Literal["workspace", "project", "uvx", "tool"]:
    """Which environment a missing-extra hint has to reach.

    The checkout comes first: ``uvx … mm init`` from a source checkout
    (``workspace``) or a project that depends on memtomem (``project``) still
    prints ``uv run mm`` next steps, which assume they run from that directory
    and so use its ``.venv``. A missing ``_profile`` is a tool install, as
    ``state=None`` is."""
    profile = (state or {}).get("_profile")
    if profile is None:
        return "tool"
    if profile.cwd_install_type == "source":
        return "workspace"
    if profile.cwd_install_type == "project":
        return "project"
    if profile.mm_binary_origin == "uvx":
        return "uvx"
    return "tool"


def _uvx_extra_prefix() -> str:
    """The ``uvx`` invocation prefix that brings every extra along.

    ``[all]`` whichever extra is missing: a re-invocation that names only
    the missing extra can come up without one the run already had. With
    ``--provider onnx --tokenizer kiwipiepy`` (uv 0.12.13, memtomem 0.7.12)
    a run from ``memtomem[onnx]`` was refused for ``korean`` and one from
    ``memtomem[korean]`` for ``onnx``.

    ``--python 3.12`` because without it uv 0.12.13 on macOS resolved
    ``memtomem[onnx]`` against a Python 3.9 that came first on ``PATH`` and
    stopped (#3485). The requirement is double-quoted so Windows Command
    Prompt passes it intact."""
    return 'uvx --python 3.12 --from "memtomem[all]"'


def _cli_command(state: dict | None, subcommand: str) -> str:
    """Format a follow-up CLI command for the active install environment.

    Reuses :func:`_extra_hint_target` and :func:`_uvx_extra_prefix` so recovery
    commands target the same environment as ``Next steps`` and the extras hints.
    """
    target = _extra_hint_target(state)
    if target in ("workspace", "project"):
        return f"uv run mm {subcommand}"
    if target == "uvx":
        return f"{_uvx_extra_prefix()} memtomem {subcommand}"
    return f"mm {subcommand}"


def _tokenizer_override_note(
    saved: str,
    effective: str,
    *,
    is_uvx: bool,
    action: str,
) -> str:
    """Explain an active tokenizer override alongside a recovery command."""
    korean_note = (
        "a kiwipiepy result also needs the korean extra installed (included by this uvx command)."
        if is_uvx
        else "a kiwipiepy result also needs the korean extra installed."
    )
    return (
        f"Saved search.tokenizer is {saved}, overridden by effective {effective}. "
        f"{action} keeps {saved}; the index rebuilt follows whichever value is in effect "
        f"when it runs (the override {effective} if still set, otherwise {saved}), and "
        f"{korean_note}"
    )


def _fts_fallback_recovery_step(state: dict | None, effective: str) -> str:
    """Actionable follow-up printed when an init-time FTS rebuild falls back."""
    is_uvx = _extra_hint_target(state) == "uvx"
    saved = (state or {}).get("tokenizer") or effective
    if saved != effective:
        cmd = _cli_command(state, f"config set search.tokenizer {saved}")
        note = _tokenizer_override_note(saved, effective, is_uvx=is_uvx, action="This command")
        return f"Run '{cmd}'. {note}"
    cmd = _cli_command(state, f"config set search.tokenizer {effective}")
    if is_uvx:
        return f"Run '{cmd}' for a {effective} index."
    return f"Install it and run '{cmd}' for a {effective} index."


def _extra_install_hint(extras: list[str], state: dict | None = None) -> str:
    """Return the recovery for one or more missing extras, branched by
    :func:`_extra_hint_target`.

    ``uv sync --extra <name>`` selects an extra of the project uv finds, not of
    memtomem: the source root ``memtomem-workspace`` defines none, and in a
    project it names the project's own extra (#3500).

    - source checkout → ``run uv sync --dev in <root>``. memtomem's own root's
      ``dev`` group holds ``memtomem[all]``, and ``--dev`` names it: with uv 0.12.13 and
      ``UV_NO_DEV=1`` set, a dry run of ``uv sync`` reported it would uninstall
      memtomem itself, and adding ``--dev`` restored the plan seen with the
      variable unset (#3507). The root is named because the checkout is detected from up
      to four levels below it, and a bare ``uv sync`` in ``packages/memtomem``
      syncs only that member (a dry run would have removed fastembed and
      kiwipiepy). A checkout is also detected when the root lists a memtomem
      requirement without those extras, and that sync installs only what it
      requests; unless :func:`_workspace_requests_extras` finds them requested,
      the hint first asks for a requirement the sync installs to request them
      (#3526). ``UV_NO_GROUP`` naming ``dev`` keeps ``--dev`` from selecting the
      group, so the hint then asks for it removed (#3820).
    - project install → add the extras to the memtomem requirement in the
      project's ``pyproject.toml``, then the project's usual sync from its root
      (see ``_PROJECT_SYNC``). ``uv add`` would write a second entry when
      memtomem sits in an optional extra or a dependency group, which
      :func:`_pyproject_depends_on_memtomem` accepts.
    - ``uvx`` run → ``uvx --python 3.12 --from "memtomem[all]" memtomem
      init`` (see :func:`_uvx_extra_prefix`), with ``--non-interactive
      <same options>`` when ``state["non_interactive"]`` is set so a scripted
      caller is not sent into the wizard. When ``korean`` is missing, the
      active database already exists under a non-``unicode61`` tokenizer, and
      the config.json snapshots before and after the optional reset check match
      and neither is ``None`` or ``_UNREADABLE`` (the reconcile pass sets
      ``state["_active_db_tokenizer"]`` only then), the hint returns ``uvx --python 3.12 --from "memtomem[all]" memtomem config
      set search.tokenizer <tokenizer>`` instead (``config set`` rebuilds on
      every run even when the saved value is unchanged, and ``[all]`` brings
      any other missing extras along). The run's own arguments are not echoed;
      they can hold a key. A tool install is a separate environment, not this
      command with the extras.
    - PyPI / ``uv tool install`` (default) → ``uv tool install --reinstall
      "memtomem[all]"`` whichever extras are missing. ``--reinstall`` replaces
      the tool environment with exactly the extras it names: with uv 0.12.13,
      reinstalling ``memtomem[korean]`` over a ``memtomem[onnx]`` install
      removed ``fastembed`` (#3495). :func:`_install_extras` runs the same
      requirement.

    Phase 3 (#363): reads ``cwd_install_type`` from :class:`RuntimeProfile`
    so the workspace-vs-tool branch lives in one place. Treats missing
    ``_profile`` as PyPI install (matches the ``state=None`` default)."""
    target = _extra_hint_target(state)
    if target == "uvx":
        active_tok = (state or {}).get("_active_db_tokenizer")
        if active_tok and active_tok != "unicode61" and "korean" in extras:
            saved = (state or {}).get("tokenizer") or active_tok
            return _cli_command(state, f"config set search.tokenizer {saved}")
        rerun = " --non-interactive <same options>" if (state or {}).get("non_interactive") else ""
        return f"{_uvx_extra_prefix()} memtomem init{rerun}"
    if target in ("workspace", "project"):
        # `_runtime_profile` sets the directory whenever it names either type.
        root = (state or {})["_profile"].cwd_install_dir
        # Prose, not a command, so the path is shown through `scrub_text` (#3512).
        shown = scrub_text(str(root))
        if target == "workspace":
            sync = f"run uv sync --dev in {shown}"
            if _uv_no_group_names_dev():
                sync += ' with "dev" removed from UV_NO_GROUP'
            if extras and _workspace_requests_extras(root, extras) is False:
                names = ", ".join(f'"{name}"' for name in extras)
                return (
                    f"make sure {_workspace_extras_condition(root)} requests {names} "
                    f'("all" covers them), then {sync}'
                )
            return sync
        names = ", ".join(f'"{name}"' for name in extras)
        pyproject = scrub_text(str(root / "pyproject.toml"))
        return (
            f"add {names} to the memtomem requirement's extras in {pyproject}, "
            f"then {_PROJECT_SYNC} in {shown}"
        )
    return f'{_EXTRA_INSTALL_HINT_PREFIX}[all]"'


def _install_extras(
    install_type: InstallType,
    extras: list[str],
    *,
    confirm: bool = False,
) -> bool:
    """Confirm-then-subprocess install for python package extras.

    Scope is intentionally narrow: python package extras only. Ollama model-
    pull and ``claude mcp add`` have different shapes (no ``install_type ×
    extras`` axis — a model name vs. a package-extras list) and stay inline
    at their current call sites. Generalizing this helper into an arbitrary
    "confirm + subprocess + fallback" runner would bloat it with call-site-
    specific prompt strings for zero reuse today.

    ``confirm`` is passed as ``default=`` to :func:`nav_confirm`: ``True``
    means Enter-is-Yes (ollama-style — the user likely wants the heavy
    model download), ``False`` means Enter-is-No (python-extras-style —
    the user has already typed through the wizard and a ``[all]`` reinstall
    is heavy).

    Only a tool install is installed into. A source checkout or a project
    install returns ``False`` without a prompt, so the caller prints the hint
    from :func:`_extra_install_hint`: the ``uv sync --extra <name>`` this ran
    there selected the project's extras, not memtomem's, and failed at the
    source root (#3500). A project needs its own ``pyproject.toml`` edited,
    which the wizard does not do.

    Non-interactive contexts (no TTY on stdin — scripted ``mm init --non-interactive
    </dev/null``, CI jobs, Docker build steps) skip the prompt entirely
    and return ``False`` so the caller falls through to the Phase 1
    hint. This is the only sensible choice: ``click.prompt`` raises
    ``Abort!`` on stdin EOF rather than returning the ``default=``, so
    without this gate the wizard would hard-exit mid-summary on
    scripted runs. The ``uvx`` hint-only branch fires BEFORE this check
    so the hint still prints in non-TTY contexts (it's informational,
    not a prompt).

    Returns ``True`` only when a subprocess actually ran and exited 0. In
    every other case — empty ``extras``, a source/project install, ``uvx``
    branch (hint-only, no install semantic), non-TTY stdin, user decline,
    ``FileNotFoundError``, ``TimeoutExpired``, or non-zero rc — returns
    ``False`` so the caller falls back to the
    Phase 1 :func:`_emit_missing_extras_warning` hint path."""
    if not extras or install_type in ("source", "project"):
        return False

    if install_type == "uvx":  # ephemeral env; a non-ephemeral install is meaningless
        # No command here: the caller's summary prints the re-run right after.
        click.echo("  (uvx is ephemeral — nothing to install into; re-run with the command below.)")
        return False

    # Non-TTY: skip prompt and defer to Phase 1 hint. Without this,
    # click.prompt raises Abort! on stdin EOF — a regression for every
    # scripted `mm init --non-interactive` pipeline that worked on v0.1.19.
    if not sys.stdin.isatty():
        return False

    # `[all]` for the reason in `_extra_install_hint`: `--reinstall` drops every
    # extra the requirement does not name.
    cmd = ["uv", "tool", "install", "--reinstall", "memtomem[all]"]
    if not nav_confirm("  Install memtomem[all] now?", default=confirm):
        return False

    click.echo(f"  Running: {' '.join(cmd)}")
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _format_size(total_bytes: int) -> str:
    """Human-readable size — ``<1 KB`` for sub-KB totals (15 tiny memo
    files shouldn't display as "0 KB"), ``N KB`` up to 1024 KB, ``N MB``
    above. Integer-only beyond the sub-KB floor to avoid fractional noise
    in the wizard's one-line advisory."""
    if total_bytes == 0:
        return "0 bytes"
    kb = total_bytes // 1024
    if kb == 0:
        return "<1 KB"
    if kb >= 1024:
        return f"{kb // 1024} MB"
    return f"{kb} KB"


def _provider_seed_hint(provider: str) -> str | None:
    """Per-provider expectation string for the large-case advisory.

    Returns ``None`` for unknown providers so the wizard falls back to a
    generic "watch the progress bar" message rather than making up a
    number. The magnitudes below come from rough bge-m3 CPU benchmarking
    (~1 ms/token) and network-latency-bound cloud calls — precise enough
    to set expectations, not so precise users will hold us to them. The
    ONNX line names no model: the default is multilingual-e5-small, and an
    explicit bge-m3 config is still possible."""
    if provider == "onnx":
        return "Local ONNX / CPU embedder → may take several minutes"
    if provider == "ollama":
        return "Ollama embedder → time varies by model; watch the progress bar"
    if provider == "openai":
        return "OpenAI API → mostly network-bound, usually under a minute"
    if provider == "none":
        return "BM25-only provider → tokenize-only, usually fast"
    return None


def _seed_with_progress(paths: list[Path]) -> bool | None:
    """Run :meth:`IndexEngine.index_path_stream` across ``paths`` with a
    single click progress bar. Used by both small-case and large-case
    branches of :func:`_maybe_seed_initial_index` so the progress surface
    is consistent whether we're seeding one primary ``memory_dir`` or the
    union of ``memory_dir`` + ``provider_dirs`` (issue #360 followup).

    Paths are streamed serially and their complete-event counters are
    aggregated into one green summary line. The progress bar length comes
    from each stream's ``discovery`` event (issue #743) — first path's
    discovery creates the bar, subsequent paths' discoveries extend it so
    the percent indicator stays accurate across the whole multi-root run
    without a duplicate ``rglob`` walk up front.

    Cancellation: a ``KeyboardInterrupt`` inside the async stream escapes
    through ``asyncio.run`` as a regular ``KeyboardInterrupt`` — caught
    here to print a yellow resume hint. ``mm index`` is idempotent
    (content-hash dedup), so the next invocation picks up where the
    cancelled run left off. Single-path runs point back at ``mm index
    <dir>`` to preserve the legacy affordance; multi-path runs point at
    ``mm web`` → Sources → Reindex All, which iterates memory_dirs
    (``web/routes/system.py`` ``/api/reindex``) — ``mm index`` is
    single-path only as of v0.1.23.

    Failure: any other ``Exception`` (missing config, embedder init
    error, IO) prints a yellow warning + manual-rerun hint and returns
    ``False``. The wizard already succeeded at writing config.json so a
    seed-only failure must not abort the overall flow.

    ``None`` means the run finished without error and found nothing to search.

    Streaming + bar lifecycle live in :mod:`memtomem.cli._index_progress`
    (shared with ``mm index`` since #656); this function owns the
    wizard-specific copy: green summary line vs ``mm index``'s legacy
    "Indexed N file(s): …" shape, multi-path resume hint via
    ``mm web``, zero-chunks yellow warning that gates the Next-steps
    step-1 annotation."""
    import asyncio

    from memtomem.errors import RetryableError

    if not paths:
        return False

    resume_hint = (
        f"mm index {_index_path_arg(paths[0])}"
        if len(paths) == 1
        else "mm web  (Sources → Reindex All)"
    )

    try:
        agg = asyncio.run(
            _run_index_with_progress(
                paths,
                label="  Seeding",
                recursive=True,
                force=False,
                namespace=None,
                path_scope="configured",
            )
        )
    except KeyboardInterrupt:
        click.echo()
        click.secho(f"  Cancelled. Resume with: {resume_hint}", fg="yellow")
        return False
    except RetryableError as e:
        # Split out ahead of the generic branch below: the engine's pre-write
        # namespace prepass (issue #2005) raises instead of returning per-file
        # errors, so this never reaches ``print_index_errors``. "Skipped" plus
        # a bare resume command reads as "this file is bad"; a transient store
        # outage during first-run setup is worth naming as retryable, since
        # re-running the seed is exactly the right move.
        click.secho(f"  Skipped initial seed (retryable): {scrub_text(str(e))}", fg="yellow")
        click.echo(f"  Resume with {resume_hint} once the chunk store is reachable.")
        return False
    except Exception as e:
        click.secho(f"  Skipped initial seed: {scrub_text(str(e))}", fg="yellow")
        click.echo(f"  Run manually later:   {resume_hint}")
        return False

    if agg["total_files"] == 0:
        return None  # Only files the index rules leave out.

    click.echo()
    # ADR-0006 PR-A: surface the redaction-blocked files and non-redaction
    # per-file errors the seed run aggregated — previously both were
    # swallowed, so a secret-bearing file vanished behind a green summary
    # (or, fully blocked, behind the wrong "upsert errors" diagnosis below).
    if len(paths) == 1:
        bypass_hint = (
            f"re-run `mm index --force-unsafe {_index_path_arg(paths[0])}` after setup to "
            "index the non-project_shared files anyway (audit-logged)."
        )
    else:
        bypass_hint = (
            "re-run `mm index --force-unsafe <dir>` on the affected dir(s) "
            "after setup to index the non-project_shared files anyway "
            "(audit-logged)."
        )
    print_blocked_summary(
        blocked=agg["blocked"],
        blocked_paths=agg["blocked_paths"],
        blocked_project_shared=agg["blocked_project_shared"],
        bypass_hint=bypass_hint,
    )
    print_exempted_summary(
        exempted=agg["exempted"],
        exempted_paths=agg["exempted_paths"],
    )
    print_index_errors(
        agg["errors"],
        retryable_errors=agg["retryable_errors"],
        retry_hint=f"resume with {resume_hint} once the cause is gone.",
    )

    # Defensive: if the stream processed files but landed zero chunks
    # (neither new nor skipped-as-unchanged), something went wrong
    # silently — per-file errors are logged but the `complete` event
    # aggregates to zero counters. Known trigger: provider=none
    # (NoopEmbedder dim=0) which leaves the ``chunks_vec`` virtual
    # table uncreated, so ``upsert_chunks`` rolls back every insert
    # (``feedback_chunks_vec_dim0_legacy.md``). Return None so the
    # Next-steps step 1 stays unmarked and the user knows to investigate
    # rather than seeing a false green success.
    if agg["indexed"] == 0 and agg["skipped"] == 0:
        if agg["blocked"] == agg["total_files"]:
            # Fully explained by the redaction gate — the blocked summary
            # above is the diagnosis; the upsert/embedder hints would point
            # the wrong way.
            return None
        if not agg["errors"]:
            click.echo(f"  None of the {agg['total_files']} file(s) found holds text to search.")
            return None
        click.secho(
            f"  Seeded {agg['total_files']} file(s) but 0 chunks were indexed — "
            "check logs for upsert errors.",
            fg="yellow",
        )
        click.secho(
            "  If you switched embedders recently, run `mm embedding-reset --mode status`.",
            fg="yellow",
        )
        return None

    click.secho(
        f"  Seeded initial index: {agg['total_files']} file(s), "
        f"{agg['indexed']} new chunk(s), {agg['skipped']} unchanged.",
        fg="green",
    )
    return True


def _offer_first_note(notes_dir: Path) -> bool:
    """Offer one first note when no memory directory holds anything to index.

    Without it a run accepted with Enter ended in an empty store, where the
    search the summary suggests finds nothing (and looks like a broken setup).
    """
    from memtomem.cli._first_note import write_first_note

    click.echo()
    try:
        wanted = click.confirm(
            f"  There is nothing to search yet. Write a first note in {scrub_text(str(notes_dir))}, "
            "so a search finds something?",
            default=True,
        )
    except click.Abort:
        return False
    if not wanted:
        return False
    note = write_first_note(notes_dir)
    if note is None or not _seed_with_progress([note]):
        raise click.ClickException(
            "Setup is not complete: the settings are saved, but the first note could not be "
            "written and indexed, so there is nothing to search. Fix the cause and run "
            "`mm init` again."
        )
    return True


def _maybe_seed_initial_index(paths: list[Path], state: dict) -> bool:
    """Offer to seed the index with what the wizard's memory dirs hold.

    ``paths`` is the union of ``state["memory_dir"]`` and any
    ``provider_dirs`` accepted during the wizard, dedup-preserving order
    (caller in :func:`_write_config_and_summary` mirrors the
    ``combined_dirs`` construction used to write ``indexing.memory_dirs``).
    Prior to this, only the primary ``memory_dir`` was scanned, so a fresh
    install with an empty ``~/memories`` and 28 auto-discovered provider
    dirs silently skipped the seed — the UX gap this change closes.

    Policy:

    1. No existing paths → silent skip.
    2. ``--non-interactive``, ``mm setup``, or no TTY → silent skip.
       ``click.confirm`` with no TTY raises ``Abort``, so we gate explicitly
       (``feedback_click_prompt_needs_isatty_gate.md``).
    3. Nothing to index in any of them → offer a first note
       (:func:`_offer_first_note`).
    4. Small (both axes under threshold) → short confirm, default Yes.
    5. Large (either axis over) → advisory + confirm, default Yes. Advisory
       surfaces the file count, total size, and a provider-specific time
       expectation (``_provider_seed_hint``). ``y`` runs the seed inline
       with a visible progress bar so minutes-long runs don't look
       hung; Ctrl-C cancels and is resumable via ``mm index`` (single
       path) or the Web UI Reindex All button (multi).

    The defaults were No, so that Enter could not start a multi-minute
    embedding job (PR #295). It ended every such run with an empty store
    instead. What PR #295 removed was a silent background scan that looked
    hung; this one is announced with its size, shows a progress bar, and can
    be cancelled and resumed.

    Returns ``True`` iff the seed actually ran (informs whether the
    Next-steps step 1 can be annotated as already-done)."""
    existing = [p for p in paths if p.exists()]
    if not existing:
        return False
    file_count = 0
    total_bytes = 0
    for p in existing:
        c, b = _collect_seed_scale(p, existing)
        file_count += c
        total_bytes += b
    if state.get("non_interactive") or not sys.stdin.isatty():
        return False
    if file_count == 0:
        return _offer_first_note(Path(state["memory_dir"]).expanduser())

    is_small = file_count <= _SEED_MAX_FILES and total_bytes <= _SEED_MAX_BYTES
    click.echo()

    # Small-case prompt: phrasing adapts to single vs multi so a user with
    # an empty ~/memories plus a tiny provider dir still sees a coherent
    # sentence instead of "in /Users/x/memories" for files that live
    # elsewhere.
    if is_small:
        if len(existing) == 1:
            prompt = (
                f"  Index the {file_count} existing file(s) in {scrub_text(str(existing[0]))} now?"
            )
        else:
            prompt = (
                f"  Index the {file_count} existing file(s) across {len(existing)} memory dirs now?"
            )
    else:
        size_str = _format_size(total_bytes)
        if len(existing) == 1:
            click.secho(
                f"  Found {file_count} file(s) ({size_str}) in {scrub_text(str(existing[0]))}.",
                fg="cyan",
            )
        else:
            click.secho(
                f"  Found {file_count} file(s) ({size_str}) across {len(existing)} memory dirs.",
                fg="cyan",
            )
        provider_hint = _provider_seed_hint(state.get("provider", ""))
        if provider_hint:
            click.secho(f"  {provider_hint}.", fg="cyan")
        if len(existing) == 1:
            click.secho(
                "  Ctrl-C cancels; resume later with `mm index <dir>` (hash-dedup safe).",
                fg="cyan",
            )
        else:
            click.secho(
                "  Ctrl-C cancels; resume later via `mm web` → Sources → Reindex All "
                "(hash-dedup safe).",
                fg="cyan",
            )
        prompt = "  Start seeding now?"

    try:
        do_seed = click.confirm(prompt, default=True)
    except click.Abort:
        return False
    if not do_seed:
        return False
    seeded = _seed_with_progress(existing)
    if seeded is None:
        return _offer_first_note(Path(state["memory_dir"]).expanduser())
    return seeded


def _maybe_offer_startup_backfill(state: dict) -> None:
    """Offer to enable ``indexing.startup_backfill`` after a successful
    inline seed.

    The wizard's seed only indexes once. Users who keep adding files to
    a ``memory_dir`` outside the running server (cloud sync, periodic
    git pull, etc.) would need to re-run ``mm index`` after every
    restart unless the backfill flag is on. Default No mirrors the
    seed prompt — same default-skip discipline (PR #295 lesson),
    visible to the user as an opt-in second confirm rather than a
    silent toggle.

    Side effect: when the user confirms, sets
    ``state["startup_backfill"] = True`` so
    :func:`_write_config_and_summary` emits
    ``indexing.startup_backfill = true`` to ``config.json``. No-op when
    not a TTY (CI, ``mm init --non-interactive``) so piped runs stay deterministic.
    """
    if not sys.stdin.isatty():
        return
    click.echo()
    try:
        enable = click.confirm(
            "  Auto-index new files on every server restart? "
            "(Useful when you sync this dir from elsewhere; off keeps "
            "fresh starts fast and you can run `mm index` or click "
            "Reindex manually)",
            default=False,
        )
    except click.Abort:
        return
    if enable:
        state["startup_backfill"] = True


def _check_extras(state: dict, needed: list[str] | None = None) -> tuple[list[str], str | None]:
    """Return ``(missing, unchecked)``: the ordered missing extras the chosen
    config will need, and ``None`` — or, when they could not be checked, an
    empty list and the reason.

    *needed* is the extras to check, in :func:`_extras_needed` order; by default
    those of the wizard's selections. The summary passes those of the config as
    written (:func:`_effective_extras_state`), which a rerun's merge can extend.

    Source/project install: probes the interpreter of the environment
    ``uv run --directory <dir>`` uses — the one ``Next steps`` will actually
    run. When uv could not name that environment, its path is not usable, it has
    no interpreter yet, or its interpreter could not be probed, the extras are
    unchecked: no other interpreter stands in (#3523). Callers branch on
    :func:`_workspace_needs_sync` first, which shows an environment-not-found
    sync line in place of this check.

    Everything else (PyPI / ``uv tool install``) uses in-process
    ``find_spec`` as before — it matches the ``mm`` binary the wizard is
    running under, which is also what the un-prefixed ``mm index`` /
    ``mm web`` commands will use.

    Order: ``onnx`` before ``web`` so the extras appear in the same order
    the dependent commands fail (``mm index`` → ``mm web``). Entries in
    ``state['_extras_warned_inline']`` are filtered out so the interactive
    ``_step_embedding`` path doesn't double-print.

    Phase 3 (#363): reads ``cwd_install_type`` from :class:`RuntimeProfile`.
    Treats missing ``_profile`` as PyPI install so tests can build minimal
    state dicts without constructing a full profile."""
    profile = state.get("_profile")
    source = profile is not None and profile.cwd_install_type in ("source", "project")
    if profile is not None and source and profile.workspace_env_error is not None:
        environment = f"`uv run --directory {profile.cwd_install_dir}` uses"
        failed = (
            f"the environment {environment} is not usable"
            if profile.workspace_env_unusable
            else f"could not ask uv which environment {environment}"
        )
        return [], f"{failed}: {profile.workspace_env_error}"
    if profile is not None and source:
        ws_py = _workspace_python(state)
        if ws_py is None:
            return [], (
                f"the environment `uv run --directory {profile.cwd_install_dir}` uses "
                "has no interpreter yet"
            )
        importable = _probe_workspace_extras(ws_py)
        if importable is None:
            return [], f"running {ws_py} to list its installed extras failed"
        have_fastembed = "fastembed" in importable
        have_web = {"fastapi", "uvicorn"}.issubset(importable)
        have_kiwipiepy = "kiwipiepy" in importable
    else:
        have_fastembed, have_web = _inproc_have_extras()
        have_kiwipiepy = _have_module("kiwipiepy")

    have = {"onnx": have_fastembed, "korean": have_kiwipiepy, "web": have_web}
    if needed is None:
        needed = _extras_needed(state)
    missing = [x for x in needed if not have[x]]
    warned = state.get("_extras_warned_inline") or set()
    return [x for x in missing if x not in warned], None


def _extras_needed(state: dict) -> list[str]:
    """The extras the chosen config needs, in :func:`_check_extras` order,
    whether or not they are installed."""
    needed: list[str] = []
    # [onnx] = fastembed. Both the embedder and the fastembed reranker share
    # this package — either on its own is enough to require the extra.
    provider = state.get("provider")
    needs_fastembed = provider == "onnx" or (
        state.get("rerank_enabled") and state.get("rerank_model")
    )
    if needs_fastembed:
        needed.append("onnx")
    # NOTE: the ``ollama`` / ``openai`` providers need NO extra. Their embedders
    # call the Ollama server / OpenAI API over HTTP via ``httpx`` (a core
    # dependency) and never import the ``ollama`` / ``openai`` PyPI clients, so
    # gating them on those packages was a false failure path that aborted valid
    # ``mm init --non-interactive --provider ollama|openai`` runs. The real preconditions are
    # the Ollama server (binary) and an OpenAI API key, neither of which a
    # package check proves.
    # [korean] = kiwipiepy. The tokenizer falls back to unicode61 at runtime
    # if kiwipiepy is absent, so missing it is not fatal — but `mm init --non-interactive
    # --tokenizer kiwipiepy` should still be caught up front (#396).
    if state.get("tokenizer") == "kiwipiepy":
        needed.append("korean")
    needed.append("web")
    return needed


# Extras that ``--non-interactive`` must refuse to write a config for when absent. ``web``
# is excluded — scripted runs often use ``--mcp skip`` without any intention
# to run the web UI, and the runtime fallback (clear ``mm web`` error on
# missing fastapi) is already loud. ``ollama`` / ``openai`` are excluded too:
# their providers run on ``httpx`` (core) without the PyPI clients, so a
# missing client never blocks a valid config (see ``_extras_needed``).
# Update this set alongside new provider/tokenizer entries in
# ``_extras_needed`` if they gain a runtime fallback that silently
# flips the user-visible config. The summary of a checkout or project with no
# ``.venv`` does not filter by it: the sync it prints must also bring ``web``,
# which Next steps' ``mm web`` needs (#3820).
_REQUIRED_EXTRAS_FOR_NON_INTERACTIVE: frozenset[str] = frozenset({"onnx", "korean"})


def _effective_extras_state(state: dict, config_path: Path) -> dict:
    """The fields :func:`_extras_needed` reads, taken from the config the runtime
    will load rather than the wizard state: a rerun's merge keeps a reranker the
    wizard did not set (#3511, #3776). ``_extras_needed`` of the result is what the
    config just written and the printed Next steps (``web``, for ``mm web``) need.
    The canonical builder applies the loader's coercion, defaults and section
    rollback; only its read of the fields those rules name is done here. The
    builder call and the check that *config_path* is the loader's file are those of
    :func:`_emit_remote_inference_summary`. When the file is not the loader's or
    the load fails, the result, unlike that summary, is the wizard state.

    Any load failure falls back, whatever it raises: this read only sizes an
    advisory hint, and it runs before the extras check, so a failure here must not
    cost the run that check. The failure is not lost: the summary's own load for
    :func:`_emit_remote_inference_summary`, later and unchanged, is where a config
    the loader refuses (a fail-closed :class:`~memtomem.errors.ConfigError`, or the
    ``RecursionError`` the JSON decoder raises on a deep enough nesting) stops
    ``mm init``."""
    from memtomem.config import _override_path
    from memtomem.config_signature import build_fresh_config

    try:
        if config_path.resolve() != _override_path().resolve():
            return state
        config = build_fresh_config(
            migrate=False, strict_overrides=False, quiet=True, validate_profile=False
        )
    except Exception:
        return state
    rerank = config.rerank
    # ``_extras_needed`` reads a wizard reranker, always fastembed and always
    # with a model; the runtime imports fastembed for any model id, even "".
    fastembed_rerank = rerank.enabled and rerank.provider.lower() == "fastembed"
    return {
        # Case-folded as the embedder factory reads it.
        "provider": config.embedding.provider.lower(),
        "rerank_enabled": fastembed_rerank,
        "rerank_model": fastembed_rerank,
        "tokenizer": config.search.tokenizer,
    }


def _emit_cwd_runtime_mismatch_banner(state: dict) -> None:
    """Info banner for ``source/project cwd + non-workspace runtime``.

    Phase 1 (#361) silenced the false missing-extras warning for this
    combination (the wizard's own interpreter is the tool env but Next-
    steps uses ``uv run mm`` which probes the workspace venv). Phase 2
    closes the UX loop by explaining the silence: users otherwise wonder
    whether the wizard did the right thing or swallowed an error.

    Trigger is orthogonal to extras presence — the mismatch is a property
    of the axes themselves, not of what's installed. Prints nothing when
    the runtime interpreter is inside the workspace venv, or when the
    install type is PyPI / tool (no cwd axis to disagree with).

    Phase 3 (#363): reads ``cwd_install_type`` and ``runtime_matches_workspace``
    from :class:`RuntimeProfile`. The legacy ``_runtime_under_workspace_venv``
    helper has been folded into ``RuntimeProfile`` (the interpreter's final
    symlink is still not followed — see ``feedback_venv_raw_path_check.md``).
    Also silent when uv could not name the workspace environment: a runtime
    that is not known to differ from it is not a mismatch."""
    profile = state["_profile"]
    if profile.cwd_install_type == "pypi":
        return
    if profile.runtime_matches_workspace or profile.workspace_env_error is not None:
        return
    cwd_type = profile.cwd_install_type
    click.echo()
    click.secho(
        f"  i  cwd: {cwd_type} / runtime: uv tool — Next steps assume `uv run mm`.",
        fg="cyan",
    )
    click.secho(
        "     If you intend to run bare `mm`, install [all] into the tool env.",
        fg="cyan",
    )


def _emit_missing_extras_warning(
    missing: list[str], state: dict, *, provider: str | None = None
) -> None:
    """Print an actionable warning about missing extras, or nothing.

    Silent when ``missing`` is empty so the common "already installed" path
    adds no output noise. When non-empty, names the missing extras, lists
    which ``Next steps`` commands will fail without them, and prints a single
    recovery. The hint is branched by install type: a source checkout gets
    ``run uv sync --dev in <root>``, preceded by the requirement the sync must
    select when the root does not show the extras requested, a project the
    requirement to edit; tool
    installs get ``uv tool install --reinstall "memtomem[all]"``
    and ``uvx`` runs a ``uvx`` re-invocation from ``memtomem[all]``, both
    whichever extras are missing (see :func:`_extra_install_hint`). On a
    ``uvx`` run this line is the only one that prints the command;
    :func:`_install_extras` says only that there is nothing to install into.

    *provider* is the embedding provider the warning describes, by default the
    wizard's; the summary passes the one the written config loads, so ``onnx``
    is said to be needed by the embedder or by a reranker accordingly."""
    if not missing:
        return
    click.echo()
    click.secho(
        f"  [!] Missing extras: {', '.join(missing)}",
        fg="yellow",
        bold=True,
    )
    if provider is None:
        provider = state.get("provider")
    embeds_with_onnx = provider == "onnx"
    if "onnx" in missing and "web" in missing:
        if embeds_with_onnx:
            click.echo(
                "      'mm add', 'mm search', 'mm index' (embeddings) and 'mm web' (UI) "
                "will fail while they are missing."
            )
        else:
            click.echo(
                "      Reranking keeps the original order and 'mm web' (UI) will fail "
                "while they are missing."
            )
    elif "onnx" in missing:
        if embeds_with_onnx:
            click.echo("      'mm add', 'mm search' and 'mm index' will fail while it is missing.")
        else:
            click.echo("      Reranking keeps the original order while it is missing.")
    elif "web" in missing:
        click.echo("      'mm web' will fail to start while it is missing.")
    click.echo(f"      → {_extra_install_hint(missing, state)}")
    if _extra_hint_target(state) == "uvx" and "korean" in missing:
        active_tok = state.get("_active_db_tokenizer")
        saved = state.get("tokenizer")
        if active_tok and active_tok != "unicode61" and saved and saved != active_tok:
            click.secho(
                "      "
                + _tokenizer_override_note(
                    saved,
                    active_tok,
                    is_uvx=True,
                    action="The command above",
                ),
                fg="yellow",
            )


def _emit_remote_inference_summary(config_path: Path, *, to_stderr: bool) -> None:
    """List the remote inference endpoints the written config puts in effect.

    Uses the loader the server uses (defaults, env, ``config.d``,
    ``config.json``). Silent when there are none, and when *config_path* is not
    the file that loader reads (a caller writing elsewhere), since the loader's
    view would then describe a different config.
    """
    from memtomem.config import _override_path
    from memtomem.config_signature import build_fresh_config
    from memtomem.errors import ConfigError
    from memtomem.inference_endpoints import NOT_COVERED, remote_endpoints

    try:
        if config_path.resolve() != _override_path().resolve():
            return
        cfg = build_fresh_config(
            migrate=False, strict_overrides=False, quiet=True, validate_profile=False
        )
    except (OSError, ValueError) as exc:
        click.secho(
            f"  Could not check for remote inference endpoints: {scrub_text(str(exc))}",
            fg="yellow",
            err=to_stderr,
        )
        return
    except ConfigError as exc:
        # The loader refuses this config, so the run ends here. The message
        # names the file, whose name is text from outside.
        raise click.ClickException(scrub_text(str(exc))) from exc
    endpoints = remote_endpoints(cfg.embedding, cfg.llm, cfg.rerank)
    if not endpoints:
        return
    click.echo(err=to_stderr)
    click.secho(
        "  Remote inference endpoints — note text leaves this machine:",
        fg="yellow",
        bold=True,
        err=to_stderr,
    )
    for ep in endpoints:
        click.echo(
            f"    - {ep.component} ({scrub_text(ep.provider)}) -> {scrub_text(ep.host)}: "
            f"sends {ep.sends}",
            err=to_stderr,
        )
    click.secho(f"  {NOT_COVERED}", dim=True, err=to_stderr)


def _validate_runtime_embedding_and_budget(cfg: Mem2MemConfig) -> None:
    """Check what startup checks beyond the loader, without network access.

    :func:`~memtomem.chunking.bounded.validate_budget_configuration` resolves
    the pinned E5 tokenizer id by downloading it, so that id is not opened here.
    Without ``tokenizers`` a local tokenizer file is not opened either: init may
    run before the environment that serves it is synced. A relative path is
    not judged: it resolves against the server's working directory, not init's.
    """
    from memtomem._file_access import expand_setting_path
    from memtomem.embedding.aliases import resolve_embedder_id
    from memtomem.embedding.memtomem_small import check_local_files
    from memtomem.embedding.profiles import (
        artifact_manifest,
        is_tokenizer_identifier,
        resolve_tokenizer,
    )

    onnx = cfg.embedding.provider.lower() == "onnx"
    quantized = onnx and cfg.embedding.onnx_variant != "fp32"
    artifact = cfg.embedding.onnx_artifact_path
    if quantized and expand_setting_path("embedding.onnx_artifact_path", artifact).is_absolute():
        artifact_manifest(
            artifact,
            resolve_embedder_id(cfg.embedding.model),
            cfg.embedding.onnx_variant,
        )
    if expand_setting_path("embedding.onnx_artifact_path", artifact).is_absolute():
        check_local_files(cfg.embedding)
    if not cfg.indexing.hard_max_chunk_tokens:
        return
    if onnx and 0 < cfg.embedding.max_sequence_tokens < cfg.indexing.chunk_model_tokens:
        raise ValueError("chunk_model_tokens exceeds ONNX max_sequence_tokens")
    tokenizer = cfg.indexing.chunk_tokenizer_path
    if is_tokenizer_identifier(tokenizer):
        return
    if not expand_setting_path("indexing.chunk_tokenizer_path", tokenizer).is_absolute():
        return
    if not resolve_tokenizer(tokenizer).is_file():
        raise ValueError(f"chunk_tokenizer_path does not exist: {tokenizer}")
    if importlib.util.find_spec("tokenizers") is None:
        return
    from memtomem.chunking.bounded import TokenBudget

    try:
        TokenBudget(cfg.indexing)
    except Exception as exc:
        # ``tokenizers`` raises a bare ``Exception`` for a malformed file.
        raise ValueError(f"chunk_tokenizer_path cannot be loaded: {tokenizer} ({exc})") from exc


_MODEL_IDENTITY_KEYS = ("provider", "model", "dimension")


def _model_coupled_fields() -> dict[str, tuple[str, ...]]:
    """The settings, by section, whose valid values depend on the embedding model."""
    from memtomem.embedding.profiles import PROFILE_INDEXING_FIELDS

    return {
        "embedding": (
            "onnx_variant",
            "onnx_artifact_path",
            "max_sequence_tokens",
            "threads",
            "onnx_batch_size",
        ),
        # Not a profile field, but valid only with a hard token budget.
        "indexing": (*PROFILE_INDEXING_FIELDS, "enrich_chunk_context"),
    }


def _configured_onnx_embedding(config_path: Path, section: object) -> EmbeddingConfig | None:
    """The ONNX embedding settings the config files hold, or ``None``.

    *section* is the ``embedding`` value of ``config.json``. The environment is left
    out: it is not there for every process that opens the store, so it cannot stand in
    for a saved setting. Other sections are left out too, because an invalid one says
    nothing about the model.
    """
    from memtomem.config import _ConfigFileSnapshot, rejected_sections
    from memtomem.config_signature import _build_config
    from memtomem.errors import ConfigError

    try:
        cfg = _build_config(
            quiet=True,
            validate_profile=False,
            _override_snapshot=_ConfigFileSnapshot(
                config_path, data={} if section is None else {"embedding": section}
            ),
            _environ={},
        )
    except (ConfigError, OSError, RuntimeError, ValueError):
        return None
    if "embedding" in rejected_sections(cfg) or cfg.embedding.provider.lower() != "onnx":
        return None
    return cfg.embedding


def _saved_onnx_embedding() -> EmbeddingConfig | None:
    """:func:`_configured_onnx_embedding` for the config as it is on disk now."""
    from memtomem.config_signature import _override_path

    path = _override_path()
    return _configured_onnx_embedding(path, _read_init_base(path)[0].get("embedding"))


_ROOT_LIST_FIELDS = ("memory_dirs", "project_memory_dirs", "read_only_memory_dirs")


def _validate_init_candidate(config_path: Path, existing: dict, init_data: dict) -> None:
    """Raise when a server could not use the config this run is about to save.

    *existing* is the config being merged into, without the keys ``--fresh``
    drops. The result goes through the canonical loader in place of
    ``config.json``, so environment variables and ``config.d`` count as they do
    at startup: they can repair a value kept in the file, or break the new
    model on their own. Only the sections that depend on the model are judged.

    When an environment variable sets the provider, model or dimension, the
    server may embed with something other than what this run chose. The embedding
    settings are then not judged; with an existing database, the reset check
    after the save can report a difference. An ``indexing`` section the server
    would ignore is still refused: the memory directory chosen here would be
    ignored with it.

    A variable cannot excuse a read-only root that overlaps a writable one
    (#4371, #4430). When a variable sets one of the root lists, the candidate
    is loaded a second time as it would be without those lists in the
    environment, and refused if that load is. ``memory_dirs`` is also compared
    with the read-only roots in effect. Not seen: an overlap that appears only
    when some of several such variables are unset. A ``MEMTOMEM_INDEXING`` value
    is judged with its root lists removed and its other fields kept; where one
    of those fields decides whether a fragment is used, unsetting the whole
    variable can load differently from what was judged.
    """
    from memtomem.config import (
        IndexingConfig,
        _ConfigFileSnapshot,
        _config_d_path,
        _read_config_fragments,
        env_var_owning,
        environment_without_indexing_fields,
        rejected_sections,
    )
    from memtomem.config_signature import _build_config
    from memtomem.errors import ConfigError

    sections: dict[str, dict] = {}
    for section in _model_coupled_fields():
        kept = existing.get(section) if isinstance(existing, dict) else None
        sections[section] = {
            **(kept if isinstance(kept, dict) else {}),
            **init_data.get(section, {}),
        }

    indexing = sections["indexing"]

    env_identity = any(env_var_owning("embedding", key) for key in _MODEL_IDENTITY_KEYS)
    # One read of config.d for both loads.
    fragments = tuple(_read_config_fragments(_config_d_path()))

    def load(environ: Mapping[str, str] | None) -> Mem2MemConfig:
        cfg = _build_config(
            quiet=True,
            strict_overrides=not env_identity,
            validate_profile=not env_identity,
            _override_snapshot=_ConfigFileSnapshot(config_path, data=sections),
            _fragment_snapshots=fragments,
            _environ=environ,
        )
        if not env_identity:
            _validate_runtime_embedding_and_budget(cfg)
        elif "indexing" in (rejected := rejected_sections(cfg)):
            raise ConfigError(f"Invalid config section [indexing]: {rejected['indexing']}")
        return cfg

    cfg = load(None)
    IndexingConfig(
        memory_dirs=indexing["memory_dirs"],
        read_only_memory_dirs=cfg.indexing.read_only_memory_dirs,
    )
    bare, root_variables = environment_without_indexing_fields(os.environ, _ROOT_LIST_FIELDS)
    if not root_variables:
        return
    try:
        load(bare)
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        # The config loads as the environment is now, so say what was set aside.
        raise ConfigError(
            f"{_config_error_text(exc)} "
            f"(loaded without the index roots set by {', '.join(root_variables)})"
        ) from exc


def _config_error_text(exc: BaseException) -> str:
    """*exc* on one line, naming the fields a pydantic report rejects.

    "Input should be a valid list" alone does not say which setting to correct.
    The loader's ``ConfigError`` names them already.
    """
    from pydantic import ValidationError

    from memtomem.config import validation_error_message

    if isinstance(exc, ValidationError):
        return validation_error_message(exc, fields=True)
    return str(exc)


def _kept_model_settings(existing: dict) -> list[tuple[str, object]]:
    """The model-coupled ``(section.key, value)`` pairs *existing* holds."""
    return [
        (f"{section}.{key}", existing[section][key])
        for section, keys in _model_coupled_fields().items()
        for key in keys
        if isinstance(existing.get(section), dict) and key in existing[section]
    ]


def _model_settings_outside_config_json(kept: set[str]) -> list[str]:
    """Name the model-coupled settings that env vars or ``config.d`` supply.

    Only values in effect: *kept* are the keys ``config.json`` holds, which win
    over ``config.d``, and there the last file wins.
    """
    from memtomem.config import _config_d_path, _read_config_fragments, env_var_owning

    directory = _config_d_path()
    unreadable = False
    try:
        fragments = list(_read_config_fragments(directory))
    except (OSError, ValueError):
        # Possibly the failure being reported; it must not replace the report.
        fragments, unreadable = [], True
    found: list[str] = []
    for section, keys in _model_coupled_fields().items():
        for key in keys:
            env_var = env_var_owning(section, key)
            if env_var is not None:
                found.append(f"{section}.{key} from {env_var}")
                continue
            if f"{section}.{key}" in kept:
                continue
            for fragment in reversed(fragments):
                values = fragment.data.get(section) if isinstance(fragment.data, dict) else None
                if isinstance(values, dict) and key in values:
                    found.append(f"{section}.{key} from {fragment.path}")
                    break
    if unreadable:
        found.append(f"a file in {directory} that cannot be read")
    return found


def _refuse_init_candidate(config_path: Path, existing: dict, exc: Exception) -> NoReturn:
    """Stop before the save, listing every setting that depends on the model.

    All of them, not a computed culprit: which ones to drop is the user's
    choice, and a value can be wrong only together with another layer's.
    ``--fresh`` is not suggested: it also drops settings outside this list.
    """
    lines = [
        f"The new configuration cannot be used, so {config_path} was not changed: "
        f"{_config_error_text(exc)}"
    ]
    kept = _kept_model_settings(existing)
    if kept:
        lines.append("  Kept from the existing config.json, and dependent on the embedding model:")
        # Each takes a number, a word or a switch. A list or an object is wrong, and is
        # named by its type because it can hold a credential.
        lines.extend(
            f"    - {name} = "
            + (
                type(value).__name__
                if isinstance(value, (dict, list))
                else _fmt_config_value(value)
            )
            for name, value in kept
        )
        # Not `mm config unset`: it accepts only fields that can change at runtime.
        lines.append("  Correct or remove the ones that do not fit the new model in that file.")
    outside = _model_settings_outside_config_json({name for name, _ in kept})
    if outside:
        lines.append("  Set outside config.json, so change them there:")
        lines.extend(f"    - {item}" for item in outside)
    raise click.ClickException("\n".join(scrub_text(line) for line in lines)) from None


def _create_scripted_memory_dir(state: dict) -> None:
    """Create ``--memory-dir`` for ``--non-interactive`` before the save.

    A path that cannot be created ends the run with nothing saved.
    """
    pending = state.get("_scripted_memory_dir")
    if not pending:
        return
    memory_path = Path(pending).expanduser()
    try:
        memory_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise click.ClickException(
            f"Could not create '{scrub_text(str(memory_path))}': {scrub_text(str(exc))}"
        ) from None


def _read_init_base(config_path: Path) -> tuple[dict, str | None]:
    """config.json as the base init merges into, and why it cannot be one.

    The base is empty when the file is missing or cannot be used. The reason is
    ``None`` for a missing file and for one that is a JSON object.
    """
    from memtomem.config import _ConfigFileSnapshot, _read_config_file

    try:
        # A file that may not be read is not a missing one: it has to be backed
        # up like any other, and Path.exists() answers False for it on 3.14.
        snapshot = _read_config_file(config_path, optional=True, require_access=True)
    except (OSError, UnicodeDecodeError) as exc:
        # The shared reader lets a decoding error escape, and other commands
        # stop on it. Init replaces the file, so it recovers instead (#4364).
        snapshot = _ConfigFileSnapshot(config_path, error=exc)
    if not snapshot.exists:
        return {}, None
    reason = snapshot.unusable_reason()
    return ({}, reason) if reason else (snapshot.data, None)


def _back_up_config(config_path: Path) -> Path:
    """Copy config.json to a ``config.json.bak-<seconds>`` beside it that did not exist.

    Raises ``OSError`` when no complete copy could be made; nothing is left behind.
    """
    stamp = int(time.time())
    attempt = 0
    while True:
        suffix = f"-{attempt}" if attempt else ""
        backup_path = config_path.with_name(f"{config_path.name}.bak-{stamp}{suffix}")
        try:
            os.close(os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            break
        except FileExistsError:
            attempt += 1
    try:
        shutil.copy2(config_path, backup_path)
    except OSError:
        backup_path.unlink(missing_ok=True)
        raise
    return backup_path


def _env_vars_for_section(section_name: str) -> list[str]:
    """Return ``os.environ`` names belonging to *section_name* (case-insensitive)."""
    section_lower = f"memtomem_{section_name}".lower()
    prefix_lower = f"{section_lower}__"
    return [
        name
        for name in os.environ
        if name.lower() == section_lower or name.lower().startswith(prefix_lower)
    ]


def _all_config_env_vars() -> list[str]:
    """Return ``os.environ`` names bound to any ``Mem2MemConfig`` section."""
    from memtomem.config import Mem2MemConfig

    prefixes = tuple(f"memtomem_{sec}".lower() for sec in Mem2MemConfig.model_fields)
    return [
        name
        for name in os.environ
        if any(
            name.lower() == prefix or name.lower().startswith(f"{prefix}__") for prefix in prefixes
        )
    ]


def _is_complex_annotation(ann: object) -> bool:
    """Whether pydantic-settings decodes *ann* as JSON from a delimiter env var."""
    import typing

    from pydantic import BaseModel

    origin = typing.get_origin(ann)
    if origin is None:
        return isinstance(ann, type) and issubclass(ann, (list, dict, set, tuple, BaseModel))
    if origin in (list, dict, set, tuple, frozenset):
        return True
    return any(_is_complex_annotation(arg) for arg in typing.get_args(ann))


def _unparseable_env_vars_for_section(section_name: str) -> list[str]:
    """Pinpoint ``MEMTOMEM_*`` variables in *section_name* whose JSON failed to parse."""
    from pydantic import BaseModel

    from memtomem.config import Mem2MemConfig, _decode_section_payload

    section_field = Mem2MemConfig.model_fields.get(section_name)
    section_cls = section_field.annotation if section_field is not None else None
    section_model = (
        section_cls
        if isinstance(section_cls, type) and issubclass(section_cls, BaseModel)
        else None
    )
    section_lower = f"memtomem_{section_name}".lower()
    prefix_lower = f"{section_lower}__"

    bad: list[str] = []
    for name in os.environ:
        lowered = name.lower()
        if lowered == section_lower:
            if _decode_section_payload(name) is None:
                bad.append(name)
        elif lowered.startswith(prefix_lower) and section_model is not None:
            field_lower = lowered[len(prefix_lower) :]
            field_info = next(
                (fi for fn, fi in section_model.model_fields.items() if fn.lower() == field_lower),
                None,
            )
            if field_info is not None and _is_complex_annotation(field_info.annotation):
                try:
                    json.loads(os.environ[name])
                except (ValueError, RecursionError):
                    bad.append(name)
    return bad or _env_vars_for_section(section_name)


def _format_env_validation_error(exc: Exception) -> str:
    """Format a ``Mem2MemConfig()`` failure naming the invalid ``MEMTOMEM_*`` variable(s)."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    from memtomem.config import env_bindings_for

    if isinstance(exc, ValidationError):
        items: list[str] = []
        for err in exc.errors():
            msg = err.get("msg", "")
            if msg.startswith("Value error, "):
                msg = msg[len("Value error, ") :]
            loc = err.get("loc", ())
            if len(loc) >= 2:
                section, field = str(loc[0]), str(loc[1])
                bindings = env_bindings_for(section, field)
                if bindings:
                    source = (
                        f"{bindings[0].name} ({section}.{field})"
                        if bindings[0].whole_section
                        else bindings[0].name
                    )
                else:
                    vars_ = _env_vars_for_section(section)
                    source = ", ".join(vars_) if vars_ else ".".join(map(str, loc))
            elif len(loc) == 1:
                section = str(loc[0])
                vars_ = _env_vars_for_section(section)
                source = ", ".join(vars_) if vars_ else section
            else:
                vars_ = _all_config_env_vars()
                source = ", ".join(vars_) if vars_ else "MEMTOMEM_*"
            items.append(f"{source}: {msg}")
        deduped = list(dict.fromkeys(items))
        if len(deduped) == 1:
            label, _, detail = deduped[0].partition(": ")
            return scrub_text(f"Invalid environment configuration ({label}): {detail}")
        lines = ["Invalid environment configuration:", *(f"  - {item}" for item in deduped)]
        return "\n".join(scrub_text(line) for line in lines)

    if isinstance(exc, SettingsError):
        match = re.search(r'for field "([^"]+)"', str(exc))
        section = match.group(1) if match else ""
        vars_ = _unparseable_env_vars_for_section(section) if section else _all_config_env_vars()
        label = ", ".join(vars_) if vars_ else "MEMTOMEM_*"
        cause = str(exc.__cause__) if exc.__cause__ is not None else str(exc)
        return scrub_text(f"Invalid environment configuration ({label}): {cause}")

    # No field is attached, so name every variable that could be the cause.
    label = ", ".join(_all_config_env_vars()) or "MEMTOMEM_*"
    return scrub_text(f"Invalid environment configuration ({label}): {exc}")


def _validate_env_config() -> None:
    """Fail cleanly with the offending ``MEMTOMEM_*`` name if the environment is invalid."""
    from pydantic import ValidationError
    from pydantic_settings import SettingsError

    from memtomem.config import Mem2MemConfig

    try:
        Mem2MemConfig()
    except (ValidationError, SettingsError, ValueError, RuntimeError) as exc:
        # RuntimeError: a path that starts with a ``~user`` that does not exist.
        raise click.ClickException(_format_env_validation_error(exc)) from None


def _write_config_and_summary(
    state: dict,
    base_dir: Path | None = None,
    fresh: bool = False,
    *,
    after_config_save: Callable[[], None] | None = None,
) -> None:
    """Write config files and show summary (runs after all steps).

    When ``fresh=True``, drop wizard-untouched canonical settings whose
    value differs from the built-in default before merging the wizard's
    choices. The keys in :data:`_FRESH_PRESERVE_KEYS` and user-added custom
    keys outside the canonical ``Mem2MemConfig`` shape are not dropped.

    The file is backed up first whenever something in it is about to be lost:
    it cannot be used, a section init writes is not an object,
    ``namespace.rules`` that provider rules are added to is not a list of
    objects, or ``--fresh`` drops at least one key. When that copy fails,
    ``config.json`` stays as it is and the memory directory is not created.
    Without such a loss there is no backup, and the config is written all
    the same."""
    # Also covers direct callers and interactive choices before config writes.
    _preflight_mcp_choice(state["mcp_choice"])
    _validate_env_config()
    if base_dir is None:
        base_dir = Path.home()
    config_dir = base_dir / ".memtomem"
    config_dir.mkdir(parents=True, exist_ok=True)

    # All install-context branching reads from the single profile struct
    # built once at init() entry. #363 Phase 3 collapsed the prior 4
    # source/project directory reads into this struct; #368 dropped the
    # parallel state keys and the follow-up removed the
    # _get_or_build_profile back-compat shim, so
    # there is now exactly one place a future install-context judgment
    # can land.
    profile = state["_profile"]
    source_install = profile.cwd_install_type == "source"

    # Write ~/.memtomem/config.json (read-merge-write to preserve non-init fields)
    click.secho("Writing configuration...", fg="green")
    config_path = config_dir / "config.json"

    # Read existing config as merge base (preserves post-init user edits).
    # What cannot be merged into (the file, or a section init writes) starts
    # over from empty, once a timestamped backup of the file has been made.
    from memtomem.config import (
        UnusableConfigFileError,
        _atomic_write_json,
        _config_write_lock,
        _relativize_config_paths_in_place,
        refuse_nonfinite_numbers,
    )
    from memtomem.embedding.identity import same_embedding_model
    from memtomem.errors import ConfigError

    # Hold the sidecar lock across the whole read→merge→write below so a
    # concurrent config writer (Web UI PATCH, another `mm` invocation) can't
    # read the pre-merge file and clobber the wizard's write (issue #1567).
    try:
        with _config_write_lock(config_path):
            existing, unusable = _read_init_base(config_path)
            # Snapshot for the preserved-values summary below — must happen BEFORE
            # merge so we can diff pre-merge vs post-write.
            existing_before = copy.deepcopy(existing)

            # Build init-target fields only. ``memory_dirs`` combines the user's
            # primary directory with any provider folders accepted in Step 4
            # (Claude memory, Claude plans, Codex memories), deduped while
            # preserving order so the primary dir always lists first.
            provider_dirs = state.get("provider_dirs", []) or []
            combined_dirs: list[str] = []
            seen: set[str] = set()
            for entry in [state["memory_dir"], *provider_dirs]:
                key = str(Path(entry).expanduser())
                if key in seen:
                    continue
                seen.add(key)
                combined_dirs.append(entry)

            indexing_block: dict = {"memory_dirs": combined_dirs, "auto_discover": False}
            # Only emit ``startup_backfill`` when the user explicitly opted in via
            # ``_maybe_offer_startup_backfill`` — leaving it unset preserves the
            # ``False`` default (PR #295 lesson) and keeps ``config.json`` minimal.
            if state.get("startup_backfill"):
                indexing_block["startup_backfill"] = True

            # A preset or a bare ``--provider onnx`` names no model. The one already
            # configured then stays, with every setting that shapes its vectors: the
            # store was indexed with them. Decided here, on what the lock protects.
            kept_model: EmbeddingConfig | None = None
            replaced_label = ""
            if state["provider"] == "onnx" and not state.get("_model_named"):
                kept_model = _configured_onnx_embedding(config_path, existing.get("embedding"))
            embedding_block: dict = {}
            if kept_model is None:
                embedding_block = {
                    "provider": state["provider"],
                    "model": state["model"],
                    "dimension": state["dimension"],
                }
            else:
                if not same_embedding_model("onnx", kept_model.model, "onnx", state["model"]):
                    replaced_label = f"{kept_model.model} ({kept_model.dimension}d)"
                state["model"] = kept_model.model
                state["dimension"] = kept_model.dimension
            state["_model_kept"] = kept_model is not None

            init_data: dict = {
                "storage": {"backend": "sqlite", "sqlite_path": state["db_path"]},
                "indexing": indexing_block,
                "namespace": {
                    "enable_auto_ns": state["enable_auto_ns"],
                    "default_namespace": state["default_ns"],
                },
                "search": {"default_top_k": state["top_k"], "tokenizer": state["tokenizer"]},
                "decay": {"enabled": state["decay_enabled"]},
            }
            if state["provider"] == "ollama":
                embedding_block["base_url"] = "http://localhost:11434"
            if state.get("api_key"):
                embedding_block["api_key"] = state["api_key"]
            if embedding_block:
                init_data["embedding"] = embedding_block
            if state.get("rerank_enabled"):
                init_data["rerank"] = {
                    "enabled": True,
                    "provider": "fastembed",
                    "model": state["rerank_model"],
                }

            # A section init writes into but cannot merge with starts over too.
            malformed = [
                section
                for section in dict.fromkeys(("embedding", *init_data))
                if section in existing and not isinstance(existing[section], dict)
            ]
            for section in malformed:
                del existing[section]
                del existing_before[section]
            # Provider rules are added to the list that is there, so it has to be one.
            rules = existing.get("namespace", {}).get("rules", [])
            if state.get("provider_rules") and not (
                isinstance(rules, list) and all(isinstance(rule, dict) for rule in rules)
            ):
                usable = rules if isinstance(rules, list) else []
                existing["namespace"]["rules"] = [r for r in usable if isinstance(r, dict)]
                malformed.append("namespace.rules")

            # Compute wizard-touched keys upfront — both --fresh drop logic and the
            # post-write Preserved block need them.
            wizard_touched_keys = _flatten_init_data_keys(init_data)
            fresh_kept_keys: set[str] = set()
            if kept_model is not None:
                wizard_touched_keys |= {f"embedding.{key}" for key in _MODEL_IDENTITY_KEYS}
                fresh_kept_keys = {f"embedding.{key}" for key in EmbeddingConfig.model_fields}

            # --fresh: drop wizard-untouched non-default canonical leftovers from
            # `existing` BEFORE merge so they don't survive the round-trip. Always
            # back up first, but only if there's at least one drop — otherwise we'd
            # litter ~/.memtomem/ with redundant `.bak-<ts>` files on every re-run.
            fresh_drops: list[tuple[str, object, object]] = []
            fresh_backup_path: Path | None = None
            if fresh:
                fresh_drops = _compute_fresh_drops(existing, wizard_touched_keys | fresh_kept_keys)
            # Before the backup, the memory directory and the save (#4328).
            retained = copy.deepcopy(existing)
            _drop_flat_keys(retained, fresh_drops)
            try:
                _validate_init_candidate(config_path, retained, init_data)
            except (ConfigError, OSError, RuntimeError, ValueError) as exc:
                _refuse_init_candidate(config_path, retained, exc)
            merged = {
                section: {**retained.get(section, {}), **fields}
                for section, fields in init_data.items()
            }
            refuse_nonfinite_numbers({**retained, **merged}, config_path)
            # One backup covers every reason to have one. It must be complete
            # before anything is created or replaced: it is the only way back.
            if unusable or malformed or fresh_drops:
                try:
                    backup_path = _back_up_config(config_path)
                except OSError as exc:
                    click.secho(
                        f"  Error: {config_path.name} must be backed up before it is "
                        f"replaced, and the copy failed ({scrub_text(str(exc))}). "
                        "Aborting to avoid data loss.",
                        fg="red",
                    )
                    raise SystemExit(1) from exc
                if unusable:
                    click.secho(
                        f"  Note: {config_path.name} was unreadable ({unusable}); backed up "
                        f"to {backup_path.name} and starting from empty.",
                        fg="yellow",
                    )
                elif malformed:
                    names = ", ".join(f"[{section}]" for section in malformed)
                    click.secho(
                        f"  Note: {names} in {config_path.name} was not usable. The file was "
                        f"backed up to {backup_path.name}, and that part was dropped.",
                        fg="yellow",
                    )
                if fresh_drops:
                    fresh_backup_path = backup_path
            _create_scripted_memory_dir(state)
            _drop_flat_keys(existing, fresh_drops)

            # Namespace preset rules from accepted provider categories — append to
            # existing ``namespace.rules`` (dedup by ``path_glob``, user rules win
            # per the A-2 decision in #296's design thread). Mutates ``existing``
            # directly because ``init_data["namespace"]`` intentionally doesn't
            # carry ``rules`` (the merge loop would overwrite user rules via
            # ``update``). Banner is printed *before* write so a partial failure
            # surfaces what was attempted.
            proposed_rules: list[tuple[str, dict]] = state.get("provider_rules") or []
            if proposed_rules:
                existing_ns = existing.setdefault("namespace", {})
                raw_rules = existing_ns.get("rules")
                existing_rules: list[dict] = raw_rules if isinstance(raw_rules, list) else []

                # Drop superseded legacy presets for the categories being applied so a
                # re-run after upgrading replaces — rather than shadows — the stale
                # rule (e.g. the codex flat ``codex`` catch-all that the per-subdir
                # split supersedes). Without this, the new subdir rules would land
                # *after* the old catch-all and never match (first-match-wins).
                proposed_cats = {cat for cat, _ in proposed_rules}
                replaced: list[tuple[str, dict]] = []
                if existing_rules:
                    kept: list[dict] = []
                    for r in existing_rules:
                        cat = _superseded_category(r, proposed_cats)
                        if cat is not None:
                            replaced.append((cat, r))
                        else:
                            kept.append(r)
                    existing_rules = kept

                to_append: list[tuple[str, dict]] = []
                to_skip: list[tuple[str, dict]] = []
                for cat, rule in proposed_rules:
                    if _rule_matches_existing(rule["path_glob"], existing_rules):
                        to_skip.append((cat, rule))
                    else:
                        to_append.append((cat, rule))

                # Drop proposals made unreachable by a surviving existing rule whose
                # recursive glob already covers their tree (first-match-wins). Without
                # this, a user-kept custom catch-all (e.g. ``~/.codex/memories/** ->
                # my-ns``) would get the proposed subdir rules appended after it —
                # dead config the banner would falsely report as added.
                existing_globs = [
                    r["path_glob"] for r in existing_rules if isinstance(r.get("path_glob"), str)
                ]
                shadowed: list[tuple[str, dict]] = []
                if existing_globs and to_append:
                    reachable: list[tuple[str, dict]] = []
                    for cat, rule in to_append:
                        if any(_glob_shadows(g, rule["path_glob"]) for g in existing_globs):
                            shadowed.append((cat, rule))
                        else:
                            reachable.append((cat, rule))
                    to_append = reachable

                _emit_rules_banner(to_append, to_skip, replaced, shadowed)
                if replaced or to_append:
                    merged_rules = list(existing_rules)
                    for _, rule in to_append:
                        merged_rules.append(dict(rule))
                    existing_ns["rules"] = merged_rules
                # Mark as wizard-touched so the Preserved block doesn't flag the
                # merged-rule list as "leftover from a prior config" on a clean
                # re-run where every preset is already present.
                wizard_touched_keys.add("namespace.rules")

            # Merge: init fields overwrite, non-init sections/fields preserved
            for section, fields in init_data.items():
                if section not in existing:
                    existing[section] = {}
                if isinstance(fields, dict) and isinstance(existing[section], dict):
                    existing[section].update(fields)
                else:
                    existing[section] = fields

            _relativize_config_paths_in_place(existing)
            _atomic_write_json(config_path, existing)
    except UnusableConfigFileError as exc:
        click.secho(f"  Error: {exc}.", fg="red")
        raise SystemExit(1) from None
    except TimeoutError:
        click.secho(
            f"  Error: could not lock {config_path.name} (another process is "
            "writing config). Re-run `mm init` in a moment.",
            fg="red",
        )
        raise SystemExit(1) from None
    click.echo(f"  Config: {scrub_text(str(config_path))}")
    if replaced_label:
        click.secho(
            f"  Kept the configured embedding model: {scrub_text(replaced_label)}. "
            "To switch: mm init --provider onnx --model <name>",
            fg="yellow",
        )
    # Only once the config is saved, and before anything below can end the run (#4023).
    _apply_deferred_wizard_writes(state)
    # Reconcile indexes before MCP registration or summary hooks can raise:
    # once ``config.json`` carries the new tokenizer, a retry sees no config
    # change, and a store without a tokenizer record would then never be
    # rebuilt (#4089).
    if after_config_save is not None:
        after_config_save()

    if fresh:
        # Reset block replaces Preserved when --fresh was passed; the keys it
        # would have flagged are exactly what we just dropped (modulo the
        # preserve list).
        _emit_reset_block(fresh_drops, fresh_backup_path)
    else:
        # Flag non-default values preserved from the previous config that
        # the wizard never asked about — e.g. mmr.enabled=true left over
        # from the Web UI's full-config dump.
        try:
            written = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            written = existing
        # Another process can rewrite the file before this read (#4117).
        if not isinstance(written, dict):
            written = existing
        _emit_preserved_block(existing_before, written, wizard_touched_keys)

    # Reuse the selected install environment so optional extras configured by
    # the wizard remain available when an editor later starts the MCP server.
    server_cmd, server_args = _mcp_server_command(profile)

    # Settings come from ~/.memtomem/config.json at startup via
    # load_config_overrides(), never from the registration's env: a setting
    # written here as a plain string once crashed the server
    # (MEMTOMEM_INDEXING__MEMORY_DIRS is a list[Path] that pydantic-settings
    # parses as a JSON array). The env carries only what is read before any
    # config is loaded — MEMTOMEM_EXTRA_TOOLS, a plain comma-separated string
    # the server reads at import time, so the `harvest` workflow's tool is
    # exposed here as it is under the plugins' bundled launch; and, for a
    # `uv run` registration, the UV_PROJECT_ENVIRONMENT uv reads before the
    # server starts.
    mcp_env = _mcp_registration_env(profile)
    wrote_registration = False

    # MCP integration
    mcp_choice = state["mcp_choice"]
    # Re-read immediately before registration. A previously absent plugin may
    # have been enabled while the wizard was running. Do not mutate the user's
    # choice: both checks must inspect the same requested operation.
    if not _preflight_mcp_choice(mcp_choice, registration=True):
        mcp_choice = 3
    if mcp_choice == 1:
        claude_cmd = ["claude", "mcp", "add", "memtomem", "-s", "user"]
        # `-e` is variadic; the `--` below ends it before the server command.
        for key, value in mcp_env.items():
            claude_cmd.extend(["-e", f"{key}={value}"])
        claude_cmd.append("--")
        claude_cmd.append(server_cmd)
        claude_cmd.extend(server_args)

        # A failed/unknown delivery must never create a second registration
        # in another scope. The account may have been written before timeout.
        try:
            result = _run(claude_cmd, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            reason = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else "unavailable"
            raise click.ClickException(
                f"Claude MCP registration {reason}; no fallback .mcp.json was written. "
                "Check `mm doctor --claude-mcp` before retrying, or use --mcp skip."
            ) from None
        if result.returncode == 0:
            wrote_registration = True
            click.secho("  Claude Code: configured (user scope)", fg="green")
            _emit_plugin_coexistence_note()
        elif "already exists" in (result.stderr or "") and not _preflight_mcp_choice(
            1, registration=True
        ):
            click.secho("  Claude Code: existing registration confirmed — skipped", fg="green")
        else:
            raise click.ClickException(
                "Claude MCP registration failed; no fallback .mcp.json was written. "
                "Check `mm doctor --claude-mcp` before retrying, or use --mcp skip."
            )
    elif mcp_choice == 2:
        _write_mcp_json(server_cmd, server_args, mcp_env)
        wrote_registration = True
        click.echo("  MCP config: wrote ./.mcp.json")
        _emit_mcp_paste_hints()
    elif mcp_choice == 4:
        kimi_path = _write_kimi_mcp_json(server_cmd, server_args, mcp_env)
        wrote_registration = True
        click.echo(f"  Kimi Code MCP config: wrote {scrub_text(str(kimi_path))}")
    elif mcp_choice == 5:
        from memtomem.cli._agent_connect import connect_claude

        click.echo("  Installing the Claude Code plugin...")
        outcome = connect_claude()
        if outcome.status == "failed":
            click.secho(f"  Claude Code: not connected. {outcome.detail}", fg="yellow")
        else:
            note = f" ({outcome.detail})" if outcome.detail else ""
            click.secho(f"  Claude Code: connected{note}", fg="green")

    # Summary
    click.echo()
    if state.get("_model_fallback"):
        click.secho("  Setup complete, with keyword search only.", fg="yellow", bold=True)
    else:
        click.secho("  Setup complete!", fg="green", bold=True)
    click.echo()
    if state["provider"] == "none":
        click.echo("  Provider:   none (BM25 keyword search only)")
    else:
        provider_label = f"{state['provider']}/{state['model']} ({state['dimension']}d)"
        click.echo(f"  Provider:   {scrub_text(provider_label)}")
    if state.get("rerank_enabled"):
        click.echo(f"  Reranker:   fastembed/{state['rerank_model']}")
    active_status: _ActiveDbStatus | None = state.get("_active_db_status")
    storage_line = f"  Storage:    {scrub_text(str(state['db_path']))}"
    if active_status is not None:
        if active_status.status == "changed" and active_status.active_db is not None:
            storage_line += (
                f" (saved; active database is {_shown_db_path(active_status.active_db)})"
            )
        elif active_status.status == "unverified":
            storage_line += " (saved; active database could not be verified)"
    click.echo(storage_line)
    click.echo(f"  Memory:     {scrub_text(str(state['memory_dir']))}")
    provider_dirs = state.get("provider_dirs", []) or []
    if provider_dirs:
        click.echo(f"  Providers:  {len(provider_dirs)} folder(s) added")
    ns_label = "auto" if state["enable_auto_ns"] else "manual"
    click.echo(f"  Namespace:  {ns_label} (default: {scrub_text(str(state['default_ns']))})")
    click.echo(f"  Search:     top_k={state['top_k']}, tokenizer={state['tokenizer']}")
    click.echo(f"  Decay:      {'on' if state['decay_enabled'] else 'off'}")
    # Install-line label is derived from the profile so the uvx case is
    # visible in the summary instead of being lumped into the generic
    # "PyPI" bucket — a v0.1.18 surprise the user hit when running
    # `uvx memtomem init` and seeing no hint that the env was ephemeral.
    if profile.cwd_install_type == "source":
        install_label = "source"
    elif profile.cwd_install_type == "project":
        install_label = "project"
    elif profile.mm_binary_origin == "uvx":
        install_label = "uvx (ephemeral)"
    elif profile.mm_binary_origin == "uv-tool":
        install_label = "uv tool"
    else:
        install_label = "PyPI"
    click.echo(f"  Install:    {install_label}")
    click.echo()
    click.echo(f"  Config:     {scrub_text(str(config_path))}")
    click.echo()
    click.secho("  All settings are stored in ~/.memtomem/config.json.", dim=True)
    if wrote_registration:
        env_names = ", ".join(mcp_env)
        click.secho(
            f"  MCP config holds the server command and {env_names} (no settings).",
            dim=True,
        )

    # Warn about missing extras (fastembed for onnx, fastapi/uvicorn for web)
    # before Next Steps so users don't hit "fastembed required" or "Web UI
    # requires the [web] extra" after following the printed commands. The
    # interactive `_step_embedding` covers the onnx case inline, but preset
    # paths (minimal/english/korean) skip that step entirely — check here so
    # every path surfaces the gap.
    #
    # Source/project install + workspace env absent (fresh worktree) →
    # the missing-extras probe has no authoritative interpreter to query;
    # show an environment-not-found sync line instead, which a project precedes
    # with the extras its config and Next steps need (#3511, #3820), and a
    # checkout too when its root does not show them requested (#3526). Otherwise probe the
    # workspace venv (if present) or in-process and emit the regular
    # warning. Issue #360 Phase 1. Both branches read the extras from the config
    # as written, which a rerun's merge can extend past the wizard's selections
    # (#3511, #3776).
    #
    # Before either branch: cwd-vs-runtime mismatch banner (#360 Phase 2).
    # Source/project cwd + non-workspace runtime → explain why the wizard
    # stays quiet about the tool-env extras and which invocation shape the
    # printed Next steps assume.
    _emit_cwd_runtime_mismatch_banner(state)
    # ``install_type_lit`` routes the missing-extras flow through
    # :func:`_install_extras`. Phase 3 (#363) makes uvx first-class — when
    # the user is running via ``uvx memtomem init``, the helper's existing
    # uvx hint-only branch fires (was dead code in v0.1.20: this site
    # never set the literal to ``"uvx"``).
    if profile.cwd_install_type == "source":
        install_type_lit: InstallType = "source"
    elif profile.cwd_install_type == "project":
        install_type_lit = "project"
    elif profile.mm_binary_origin == "uvx":
        install_type_lit = "uvx"
    else:
        install_type_lit = "tool"
    effective = _effective_extras_state(state, config_path)
    needed = _extras_needed(effective)
    if _workspace_needs_sync(state):
        click.echo()
        env_path = profile.selected_workspace_env_path or (
            _uv_project_environment(profile.cwd_install_dir, profile.uv_project_environment)
            if profile.cwd_install_dir is not None
            else Path(".venv")
        )
        env_shown = scrub_text(str(env_path))
        if source_install:
            sync_line = f"Workspace {env_shown} not found — {_extra_install_hint([], state)} first."
            # memtomem's own root requests `memtomem[all]`; a root that does not show
            # the extras requested gets them named before the sync (#3526).
            root = profile.cwd_install_dir
            if needed and root is not None and _workspace_requests_extras(root, needed) is False:
                names = ", ".join(f'"{name}"' for name in needed)
                click.secho(
                    f"  This config and the commands below need memtomem extras: {names}. "
                    f"Before syncing, make sure {_workspace_extras_condition(root)} requests "
                    'them ("all" covers them).',
                    fg="yellow",
                )
        else:
            shown = scrub_text(str(profile.cwd_install_dir))
            sync_line = f"Project {env_shown} not found — {_PROJECT_SYNC} in {shown} first."
            # A sync installs only what the requirement names (#3511). Nothing is
            # probed here and the requirement may already be `memtomem[all]`, so
            # the edit is conditional. `web` is always named: Next steps run
            # `mm web` (#3820).
            if needed:
                names = ", ".join(f'"{name}"' for name in needed)
                pyproject = scrub_text(str(profile.cwd_install_dir / "pyproject.toml"))
                click.secho(
                    f"  This config and the commands below need memtomem extras: {names}. "
                    f"Before syncing, add to the memtomem requirement in {pyproject} any it "
                    'does not already include ("all" covers them).',
                    fg="yellow",
                )
        click.secho(f"  {sync_line}", fg="yellow")
    else:
        missing, unchecked = _check_extras(state, needed)
        if unchecked is not None:
            click.echo()
            # The reason carries workspace and environment paths.
            click.secho(f"  Extras not checked: {scrub_text(unchecked)}.", fg="yellow")
        elif missing:
            # A scripted run is not asked to install: the extras the config keeps
            # from an earlier run were not checked by the pre-write gate, which reads
            # the flags. The uvx branch only prints a line, so it still runs.
            offer = not state.get("non_interactive") or install_type_lit == "uvx"
            installed = offer and _install_extras(install_type_lit, missing, confirm=False)
            if installed:
                click.echo()
                click.secho(
                    f"  Installed missing extras: {', '.join(missing)}.",
                    fg="green",
                )
            else:
                _emit_missing_extras_warning(missing, state, provider=effective.get("provider"))

    # Before anything is indexed: which configured endpoints will receive note
    # text. Read from the merged effective config, not the wizard's choices,
    # so a preserved remote LLM, a kept custom base_url or an env override
    # shows up too.
    _emit_remote_inference_summary(config_path, to_stderr=bool(state.get("non_interactive")))

    # Offer to seed the initial index inline (TTY-only, default Yes), with a
    # visible progress bar and Ctrl-C resume hint so long runs don't look
    # hung. See _maybe_seed_initial_index for the full policy.
    #
    # Seed scope = union of primary memory_dir + provider_dirs, deduped
    # while preserving order. Mirrors the combined_dirs construction
    # above so the seed's file-count / bytes advisory matches what the
    # wizard actually wrote to ``indexing.memory_dirs``. Without this,
    # a fresh install with empty ``~/memories`` + 28 auto-discovered
    # provider dirs silently skipped the seed entirely.
    memory_dir_path = Path(state["memory_dir"]).expanduser()
    provider_paths = [Path(p).expanduser() for p in (state.get("provider_dirs", []) or [])]
    seed_paths: list[Path] = []
    seen_seed_keys: set[str] = set()
    for p in [memory_dir_path, *provider_paths]:
        key = str(p)
        if key in seen_seed_keys:
            continue
        seen_seed_keys.add(key)
        seed_paths.append(p)
    # A diagnosed embedding switch the run did not finish (#3932). Indexing is
    # refused until the reset runs, and after it a plain seed matches the
    # surviving chunks by content hash and writes no vectors, so the seed is
    # not offered: Next steps name the commands instead.
    switch: _EmbeddingSwitch | None = state.get("_embedding_switch")
    if active_status is not None and active_status.status != "checked":
        seeded = False
    elif switch is not None:
        seeded = False
    else:
        seeded = _maybe_seed_initial_index(seed_paths, state)
        if seeded:
            _maybe_offer_startup_backfill(state)

    click.echo()
    click.secho("  Next steps:", fg="cyan")
    run_prefix = "uv run " if profile.cwd_install_type in ("source", "project") else ""
    # Step 1 seeds the initial index: the FileWatcher (started by
    # `mm server`) is reactive-only and won't scan pre-existing files
    # in memory_dirs. After this one-shot, subsequent edits are
    # auto-indexed. `mm index` is idempotent (content-hash dedup) so
    # re-runs are safe. See docs/guides/configuration.md#memory_dirs.
    # When _maybe_seed_initial_index already ran, the hint is annotated
    # so users don't think they need to run it a second time. Multi-dir
    # + unseeded case points at the Web UI Reindex All button because
    # ``mm index`` CLI is single-path only (v0.1.23) — suggesting
    # ``mm index ~/memories`` would miss the 28 provider dirs entirely.
    # In that branch step 1 already opens `mm web`, so the legacy step 3
    # ("mm web (browse...)") is folded in as a trailing clause to avoid
    # printing the same command on two lines (UX cleanup, 2026-04-29).
    multi_dir_unseeded = (not seeded) and len(seed_paths) > 1
    if active_status is not None and active_status.status != "checked":
        status_cmd = _cli_command(state, "embedding-reset --mode status")
        show_cmd = _cli_command(state, "config show")
        if active_status.status == "changed" and active_status.active_db is not None:
            shown_active = _shown_db_path(active_status.active_db)
            shown_checked = _shown_db_path(active_status.checked_db)
            click.echo(
                f"    1. {show_cmd}  "
                f"(active database is {shown_active}, not {shown_checked} — "
                f"verify it and run '{status_cmd}' before indexing)"
            )
        else:
            click.echo(
                f"    1. {show_cmd}  "
                "(active database could not be verified — "
                f"fix configuration and run '{status_cmd}' before indexing)"
            )
        click.echo(f"    2. {run_prefix}mm search 'your first query'")
        click.echo(f"    3. {run_prefix}mm web  (browse & manage your memories)")
    elif switch is not None:
        # The generic step 1 is wrong here: a plain `mm index` exits non-zero
        # while the reset is pending, and writes no vectors for the surviving
        # chunks after it (#3932). `mm index` takes one path and re-embeds only
        # what was indexed from it, so several memory_dirs get the same command
        # once each, and so does a path indexed from outside them (an earlier
        # memory dir, say).
        stop_first = "stop mm web, the MCP server and any running mm index first"
        rows: list[str] = []
        if not switch.reset_done:
            if state.get("_fts_recovery_listed"):
                rows.append(
                    f'Run the two commands listed above under "Run in order"  ({stop_first})'
                )
            else:
                apply_cmd = _cli_command(state, "embedding-reset --mode apply-current")
                rows.append(f"{apply_cmd}  (finishes the embedding switch; {stop_first})")
        notes: list[str] = []
        if switch.reembed:
            notes.append("re-embeds what was indexed from this directory")
            if switch.reset_done:
                notes.append("a plain index writes no vectors for it")
        if len(seed_paths) > 1:
            show_cmd = _cli_command(state, "config show")
            notes.append(
                f"repeat for each of the {len(seed_paths)} memory_dirs, listed by '{show_cmd}'"
            )
        if switch.reembed:
            notes.append("repeat it for any other path you indexed")
        force = "--force " if switch.reembed else ""
        index_row = _cli_command(state, f"index {force}{state['memory_dir']}")
        rows.append(f"{index_row}  ({'; '.join(notes)})" if notes else index_row)
        rows.append(f"{run_prefix}mm search 'your first query'")
        rows.append(f"{run_prefix}mm web  (browse & manage your memories)")
        for number, row in enumerate(rows, 1):
            click.echo(f"    {number}. {row}")
    elif seeded:
        click.echo(
            f"    1. {run_prefix}mm index {_index_path_arg(state['memory_dir'])}"
            "  (already seeded — re-run only if you add files)"
        )
        click.echo(f"    2. {run_prefix}mm search 'your first query'")
        click.echo(f"    3. {run_prefix}mm web  (browse & manage your memories)")
    elif multi_dir_unseeded:
        click.echo(
            f"    1. {run_prefix}mm web  "
            f"(Sources → Reindex All to index {len(seed_paths)} memory_dirs, "
            "then browse & manage your memories)"
        )
        click.echo(f"    2. {run_prefix}mm search 'your first query'")
    else:
        click.echo(f"    1. {run_prefix}mm index {_index_path_arg(state['memory_dir'])}")
        click.echo(f"    2. {run_prefix}mm search 'your first query'")
        click.echo(f"    3. {run_prefix}mm web  (browse & manage your memories)")
    if state.get("_model_fallback"):
        click.echo()
        echo_semantic_search_commands(state)
    if profile.mm_binary_origin == "uvx":
        # uvx envs are destroyed when the process exits — the next `mm web`
        # invocation starts in a fresh ephemeral env that won't have any
        # extras installed. Surface the permanent-install path so users
        # don't think `uvx memtomem init` left a usable setup behind.
        click.echo()
        click.secho(
            "  uvx is ephemeral — the env above is destroyed when this command exits.",
            fg="yellow",
        )
        click.secho(
            '  For repeat use, install permanently: uv tool install --python 3.12 "memtomem[all]"',
            fg="yellow",
        )
    click.echo()


def _merge_mcp_server_entry(mcp_path: Path, server_entry: dict) -> None:
    """Merge the memtomem entry into ``mcp_path``'s ``mcpServers``, atomically.

    This runs as one of ``mm init``'s last steps — ``config.json`` is already
    written — so failures here must not corrupt the editor's MCP config for
    every configured server, and must surface as an actionable message
    instead of a traceback that leaves the run half-applied (#1568):

    - a hand-edited file that no longer parses (trailing comma, comment) or
      has the wrong JSON shape is refused with a fix-or-remove hint, and
      left byte-for-byte untouched;
    - the write goes through ``atomic_write_text`` (tempfile + fsync +
      ``os.replace``) so a crash mid-write can't truncate the file.
    """
    from memtomem.context._atomic import atomic_write_text

    # ``os.replace`` would swap a symlinked config out for a regular file,
    # silently disconnecting a dotfile-managed target — resolve and write
    # through to the real file instead. Error messages keep the user-facing
    # ``mcp_path`` spelling.
    target = mcp_path.resolve()
    shown_path = scrub_text(str(mcp_path))

    existing: dict = {}
    mode = 0o644
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise click.ClickException(
                f"existing {shown_path} is not valid JSON: {scrub_text(str(exc))} — "
                "fix or remove it and re-run mm init"
            ) from exc
        if not isinstance(existing, dict):
            raise click.ClickException(
                f"existing {shown_path} is not a JSON object "
                f"(got {type(existing).__name__}) — fix or remove it and re-run mm init"
            )
        # ``os.replace`` swaps the inode, so carry the current permissions
        # over instead of silently loosening a user-tightened file to 0o644.
        try:
            mode = target.stat().st_mode & 0o777
        except OSError:
            pass
    servers = existing.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise click.ClickException(
            f'"mcpServers" in {shown_path} is not a JSON object '
            f"(got {type(servers).__name__}) — fix or remove it and re-run mm init"
        )
    servers["memtomem"] = server_entry
    atomic_write_text(target, json.dumps(existing, indent=2), mode=mode)


def _mcp_registration_env(profile: RuntimeProfile) -> dict[str, str]:
    """Env written into every registration `mm init` creates.

    ``MEMTOMEM_EXTRA_TOOLS``, from the plugins' launch contract
    (``contract.toml [core] extra_tools``) so the two cannot drift. The rest of
    that launch env stays out: ``MEMTOMEM_TOOL_MODE=core`` would override a
    mode the client's environment sets, and ``ORT_DISABLE_TELEMETRY`` is
    already defaulted by ``memtomem/__init__.py``.

    A ``uv run --directory`` registration (source checkout or project) also
    carries the ``UV_PROJECT_ENVIRONMENT`` the wizard's environment set, as
    given: it chose the environment the extras were checked in, and a client
    launched without it would run the server in ``<root>/.venv`` (#3524). uv
    resolves a relative value against the workspace root, not the client's
    cwd (uv 0.12.17, measured). The other registrations do not get it: a
    persistent install names its interpreter, and ``uvx --isolated`` runs in
    a tool environment, not a project's.
    """
    env = {"MEMTOMEM_EXTRA_TOOLS": LAUNCH_ENV["MEMTOMEM_EXTRA_TOOLS"]}
    if profile.cwd_install_type in ("source", "project") and profile.uv_project_environment:
        env["UV_PROJECT_ENVIRONMENT"] = profile.uv_project_environment
    return env


def _mcp_server_entry(server_cmd: str, server_args: list[str], mcp_env: dict[str, str]) -> dict:
    server_entry: dict = {
        "command": server_cmd,
        "args": server_args,
    }
    if mcp_env:
        server_entry["env"] = mcp_env
    return server_entry


def _write_mcp_json(server_cmd: str, server_args: list[str], mcp_env: dict[str, str]) -> None:
    """Write or update .mcp.json in current directory."""
    _merge_mcp_server_entry(Path(".mcp.json"), _mcp_server_entry(server_cmd, server_args, mcp_env))


def _write_kimi_mcp_json(server_cmd: str, server_args: list[str], mcp_env: dict[str, str]) -> Path:
    """Write or update Kimi Code's MCP config file."""
    from memtomem.context._kimi_home import kimi_code_home

    mcp_path = kimi_code_home() / "mcp.json"
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    _merge_mcp_server_entry(mcp_path, _mcp_server_entry(server_cmd, server_args, mcp_env))
    return mcp_path


# ── Preset quick-setup helpers ────────────────────────────────────────


class _AdvancedSelected(Exception):
    """Raised by ``_step_preset_picker`` when the user picks Advanced.

    Breaks out of the combined preset ``run_steps`` so the caller can
    dispatch the full 10-step wizard. See the default-interactive branch
    in :func:`init`.
    """


def _step_preset_picker(state: dict) -> None:
    """First step of the default interactive path — pick a preset or Advanced.

    Advanced raises :class:`_AdvancedSelected` so the caller can dispatch
    the full 10-step wizard. The three preset entries apply the preset
    inline via :func:`_apply_preset` and set ``state["_preset_choice"]``
    so the rest of ``run_steps`` can continue with ``_step_memory_dir``,
    ``_step_provider_dirs_auto``, and ``_step_mcp`` against fully
    populated state. Re-entry via ``"b"`` is safe — :func:`_apply_preset`
    overwrites the full preset surface.
    """
    # First step — "b" is a no-op here, so only advertise "q: quit".
    click.secho("  Choose setup style:", fg="yellow", bold=True)
    click.echo(click.style("  (q: quit)", dim=True))
    click.echo()

    ordered: list[str] = ["minimal", "english", "korean"]
    onnx_will_work = _onnx_preset_will_work(state)
    for i, name in enumerate(ordered, start=1):
        spec = PRESETS[name]  # type: ignore[index]
        needs_extra = spec.provider == "onnx" and not onnx_will_work
        click.echo(f"    [{i}] {spec.label}{' — needs memtomem[onnx]' if needs_extra else ''}")
        click.echo(f"        {spec.description}")
    advanced_idx = len(ordered) + 1
    click.echo(f"    [{advanced_idx}] Advanced — full 10-step wizard (all options)")
    click.echo()

    default = ordered.index("english" if onnx_will_work else "minimal") + 1
    choice = nav_prompt("  Select", type=click.IntRange(1, advanced_idx), default=default)
    click.echo()

    if choice == advanced_idx:
        raise _AdvancedSelected()

    if not state.get("_db_path_flag"):
        refusal = _default_db_path_refusal()
        if refusal is not None:
            # Every preset saves the generated default; Advanced asks for the path.
            click.echo(click.style(f"  {refusal}", fg="red"))
            if sys.platform != "win32":
                click.echo(f"  Choose [{advanced_idx}] Advanced to type a database path.")
            click.echo()
            raise StepRetry()

    state["_preset_choice"] = ordered[choice - 1]
    _apply_preset(state, state["_preset_choice"])


def _apply_preset(state: dict, preset_name: str) -> None:
    """Populate ``state`` with a preset's bundled defaults.

    Mirrors the flat keys individual ``_step_*`` functions write so the
    downstream ``_write_config_and_summary`` merge path is unchanged.
    Does NOT touch ``memory_dir`` or ``mcp_choice`` — those remain asked
    interactively (or come from explicit CLI flags).
    """
    spec = get_preset(preset_name)
    state["provider"] = spec.provider
    state["model"] = spec.model
    state["dimension"] = spec.dimension
    state["_model_named"] = False
    state["api_key"] = ""
    # Drop any stale rerank_model before reapplying — otherwise a
    # re-pick from a rerank-enabled preset to a rerank-disabled one
    # (#371 "b" navigation) leaves the old rerank_model string in
    # state. Downstream readers gate on rerank_enabled first so the
    # stale value is benign today, but the docstring promises a full
    # preset-surface overwrite — honoring that avoids future surprises.
    state.pop("rerank_model", None)
    state["rerank_enabled"] = spec.rerank_enabled
    if spec.rerank_enabled and spec.rerank_model is not None:
        state["rerank_model"] = spec.rerank_model
    state["tokenizer"] = spec.tokenizer
    state["top_k"] = spec.default_top_k
    state["enable_auto_ns"] = spec.enable_auto_ns
    state["default_ns"] = spec.default_namespace
    state["decay_enabled"] = spec.decay_enabled
    state["db_path"] = _default_db_path()
    state["settings_hooks"] = False
    state["_preset_applied"] = preset_name


@silent_step
def _step_provider_dirs_auto(state: dict) -> None:
    """Auto-apply detected provider memory folders for preset 2/3.

    Respects the preset's ``autodetect_providers`` flag: when False (minimal),
    skips without scanning. When True, scans via ``_detect_provider_dirs``,
    adds every detected category, emits a banner listing what was added (or
    a one-line message when nothing was detected so the skip isn't silent).

    Marked ``@silent_step`` because this function has no ``nav_prompt`` /
    ``nav_confirm`` call — it only emits banners. ``run_steps`` skips past
    it during back-navigation so ``b`` at the next step (``_step_mcp``) lands
    on the previous *interactive* step (``_step_memory_dir``) instead of
    re-running the banner and falling through to ``_step_mcp`` again. (#421)
    """
    preset_name = state.get("_preset_applied")
    if preset_name is None:
        state.setdefault("provider_dirs", [])
        state.setdefault("provider_rules", [])
        return

    spec = get_preset(preset_name)
    if not spec.autodetect_providers:
        state["provider_dirs"] = []
        state["provider_rules"] = []
        return

    from memtomem.config import _detect_provider_dirs

    grouped = _detect_provider_dirs()
    available = {cat: dirs for cat, dirs in grouped.items() if dirs}

    if not available:
        click.echo(
            "  No provider memory folders detected (checked: ~/.claude/projects, "
            "~/.claude/plans, ~/.codex/memories)."
        )
        click.echo("  Run 'mm init --advanced' later to add custom paths.")
        click.echo()
        state["provider_dirs"] = []
        state["provider_rules"] = []
        return

    selected: list[Path] = []
    accepted_categories: list[str] = []
    for cat in ("claude-memory", "claude-plans", "codex"):
        dirs_for_cat = available.get(cat, [])
        if dirs_for_cat:
            selected.extend(dirs_for_cat)
            accepted_categories.append(cat)

    state["provider_dirs"] = [str(p) for p in selected]
    state["provider_rules"] = [
        (cat, rule) for cat in accepted_categories for rule in _proposed_rules_for_category(cat)
    ]
    click.secho(
        f"  Auto-added {len(selected)} provider folder(s) "
        f"from {len(accepted_categories)} categor"
        f"{'y' if len(accepted_categories) == 1 else 'ies'}.",
        fg="green",
    )
    for cat in accepted_categories:
        n = len(available[cat])
        suffix = "dir" if n == 1 else "dirs"
        click.echo(f"    • {cat} ({n} {suffix})")
    click.echo()


def _resolve_provider_dirs_non_interactive(
    state: dict,
    preset_name: str,
    include_providers: tuple[str, ...],
) -> None:
    """Compute ``provider_dirs`` / ``provider_rules`` for the scripted path.

    Union of the preset's autodetect set (when ``autodetect_providers`` is
    True) and any categories named via ``--include-provider``. Categories
    without detected dirs are silently skipped — mirrors the legacy
    non-interactive policy (no error if a user asks for ``codex`` on a
    Claude-only box).
    """
    from memtomem.config import _detect_provider_dirs

    spec = get_preset(preset_name)
    grouped = _detect_provider_dirs()
    categories_to_add: set[str] = set()
    if spec.autodetect_providers:
        categories_to_add.update(cat for cat, dirs in grouped.items() if dirs)
    for explicit in include_providers:
        if grouped.get(explicit):
            categories_to_add.add(explicit)

    provider_dirs: list[str] = []
    provider_rules: list[tuple[str, dict]] = []
    for cat in ("claude-memory", "claude-plans", "codex"):
        if cat in categories_to_add:
            for d in grouped.get(cat, []):
                provider_dirs.append(str(d))
            for rule in _proposed_rules_for_category(cat):
                provider_rules.append((cat, rule))
    state["provider_dirs"] = provider_dirs
    state["provider_rules"] = provider_rules


def _override_from_flags(
    state: dict,
    *,
    provider: str | None,
    model: str | None,
    tokenizer: str | None,
    memory_dir: str | None,
    db_path: str | None,
    namespace: str | None,
    auto_ns: bool,
    top_k: int | None,
    decay: bool,
    api_key: str | None,
    mcp_mode: str | None,
) -> None:
    """Apply explicit CLI flag values over preset-populated state.

    Called after ``_apply_preset`` in every preset branch (non-interactive,
    explicit ``--preset``, interactive picker) so flag precedence is
    consistent: preset sets the baseline, explicit flags win. ``--provider``
    also refreshes ``dimension`` via ``_MODEL_DIMS`` to match the
    non-interactive block's behavior.
    """
    if model is not None and not model.strip():
        if (provider or state.get("provider")) == "onnx":
            # An empty ONNX model means the default one, so it names nothing.
            model = None
    if provider is not None:
        # Only reset the preset-populated model/dimension when the user
        # actually switches to a different provider AND hasn't supplied
        # their own --model. `mm init --preset korean --provider onnx`
        # must keep korean's E5 model (same provider); `--preset korean
        # --provider ollama` must fall back to ollama's default model.
        provider_changed = provider != state.get("provider")
        state["provider"] = provider
        if provider_changed and model is None:
            if provider == "none":
                state["model"] = ""
                state["dimension"] = 0
            else:
                defaults = {
                    "onnx": ("multilingual-e5-small", 384),
                    "ollama": ("nomic-embed-text", 768),
                    "openai": ("text-embedding-3-small", 1536),
                }
                if provider in defaults:
                    default_model, default_dim = defaults[provider]
                    state["model"] = default_model
                    state["dimension"] = default_dim
    if model is not None:
        state["_model_named"] = True
        state["model"] = model
        state["dimension"] = _model_dimension(
            state.get("provider"), model, state.get("dimension", 0)
        )
    if tokenizer is not None:
        state["tokenizer"] = tokenizer
    if memory_dir is not None:
        state["memory_dir"] = memory_dir
    if db_path is not None:
        state["db_path"] = db_path
    if namespace is not None:
        state["default_ns"] = namespace
    if auto_ns:
        state["enable_auto_ns"] = True
    if top_k is not None:
        state["top_k"] = top_k
    if decay:
        state["decay_enabled"] = True
    if api_key is not None:
        state["api_key"] = api_key
    if mcp_mode is not None:
        state["mcp_choice"] = _MCP_MODE_CHOICES.get(mcp_mode, 3)


def set_up_with_defaults(preset: str, memory_dir: str) -> dict:
    """Write a new config from *preset* without questions, for ``mm setup``.

    The scripted branch of :func:`init` with two differences: the model is
    downloaded here rather than on first use, so a setup that says it finished
    did, and every agent memory folder the wizard offers is included. Returns
    the wizard state; the summary init prints is dropped, because ``mm setup``
    goes on to do what it suggests.
    """
    import contextlib
    import io

    refusal = _default_db_path_refusal()
    if refusal is not None:
        raise click.UsageError(refusal)
    _validate_env_config()
    state: dict = {
        "_profile": _runtime_profile(),
        "non_interactive": True,
        "_download_model": True,
        "_db_path_flag": False,
        "mcp_choice": _MCP_MODE_CHOICES["skip"],
    }
    _apply_preset(state, preset)
    state["memory_dir"] = memory_dir
    _resolve_provider_dirs_non_interactive(
        state, preset, ("claude-memory", "claude-plans", "codex")
    )
    if not Path(memory_dir).expanduser().exists():
        state["_scripted_memory_dir"] = memory_dir
    _fall_back_when_model_unavailable(state)
    previous_fts = _previous_fts_target()
    summary = io.StringIO()
    try:
        with contextlib.redirect_stdout(summary):
            _write_config_and_summary(
                state, after_config_save=lambda: _reconcile_indexes(state, previous_fts)
            )
    except BaseException:
        click.echo(summary.getvalue())
        raise
    return state


# ── CLI entry point ───────────────────────────────────────────────────


# ``--mcp`` value → the connect step's menu number (see ``_step_mcp``).
_MCP_MODE_CHOICES: dict[str, int] = {"claude": 1, "json": 2, "skip": 3, "kimi": 4, "plugin": 5}


_MODEL_DIMS: dict[str, int] = {
    "all-MiniLM-L6-v2": 384,
    "bge-small-en-v1.5": 384,
    "nomic-embed-text": 768,
    "bge-m3": 1024,
    "multilingual-e5-small": 384,
    "intfloat/multilingual-e5-small": 384,
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
}


def _model_dimension(provider: str | None, model: str, fallback: int) -> int:
    """The dimension of *model* under *provider*, or *fallback* if unknown.

    An ONNX name is looked up by the fastembed id it loads, so any alias or
    case the loader accepts gets its dimension (#2608). Other providers send
    the name to their API verbatim, so their lookup stays exact.
    """
    if (provider or "").strip().lower() == "onnx":
        from memtomem.embedding.aliases import ONNX_EMBEDDER_MODELS, resolve_embedder_id

        resolved = resolve_embedder_id(model)
        for full_id, dimension, _size_mb in ONNX_EMBEDDER_MODELS.values():
            if full_id == resolved:
                return dimension
    return _MODEL_DIMS.get(model, fallback)


@click.command("init")
@click.option(
    "--non-interactive",
    is_flag=True,
    help=(
        "Skip the wizard. Without --preset this applies `--preset minimal` "
        "(BM25-only, no embeddings); scripts should pass an explicit "
        "--preset."
    ),
)
@click.option(
    "-y",
    "legacy_yes",
    is_flag=True,
    help=(
        "Accepted and ignored; it does not answer `mm init`'s prompts. "
        "It was a deprecated alias for --non-interactive through "
        "0.4.x; use --non-interactive in scripts."
    ),
)
@click.option(
    "--provider",
    type=click.Choice(["none", "onnx", "ollama", "openai"]),
    default=None,
    help=(
        "Embedding provider: none (keyword search only, no embeddings), "
        "onnx (local), ollama (an Ollama server), or openai (cloud; see --api-key)."
    ),
)
@click.option("--model", default=None, help="Embedding model name")
@click.option("--memory-dir", default=None, help="Memory directory path")
@click.option("--db-path", default=None, help="SQLite DB path")
@click.option("--namespace", default=None, help="Default namespace")
@click.option("--auto-ns", is_flag=True, default=False, help="Auto-assign namespace from folder")
@click.option("--top-k", default=None, type=int, help="Results per search")
@click.option(
    "--tokenizer",
    type=click.Choice(["unicode61", "kiwipiepy"]),
    default=None,
    help=(
        "Keyword-search tokenizer: unicode61 (English and most languages) "
        "or kiwipiepy (Korean word splitting; needs the kiwipiepy package)."
    ),
)
@click.option("--decay", is_flag=True, default=False, help="Enable time-decay")
@click.option("--api-key", default=None, help="OpenAI API key")
@click.option(
    "--mcp",
    "mcp_mode",
    type=click.Choice(["claude", "plugin", "kimi", "json", "skip"]),
    default=None,
    help=(
        "Connect an editor: plugin (installs the Claude Code plugin, user scope), "
        "claude (runs `claude mcp add`, user scope), "
        "json (writes ./.mcp.json in the current directory), "
        "kimi (writes Kimi Code's mcp.json), or skip."
    ),
)
@click.option(
    "--include-provider",
    "include_providers",
    type=click.Choice(["claude-memory", "claude-plans", "codex"]),
    multiple=True,
    help=(
        "Include provider memory folders in indexing (repeatable). Without this "
        "flag, non-interactive runs add no provider folders. Options: "
        "claude-memory (~/.claude/projects/*/memory/), claude-plans "
        "(~/.claude/plans/), codex (~/.codex/memories/)."
    ),
)
@click.option(
    "--fresh",
    is_flag=True,
    default=False,
    help=(
        "Remove from config.json the wizard-untouched canonical settings that "
        "differ from the built-in defaults. When an ONNX preset or --provider onnx "
        "runs without --model, the embedding settings of a configured ONNX model stay. "
        "Does not remove user-added custom keys, credentials (api_key/secret, Langfuse "
        "keys), endpoints (base_url/url/host), protection settings (read_only_memory_dirs, "
        "index_masking_manifest_path), and several user-curated lists (exclude_patterns, "
        "namespace.rules, etc). Backs up the previous config.json to "
        "config.json.bak-<ts> only if at least one key is dropped. For "
        "fine-grained control, edit ~/.memtomem/config.json directly or use "
        "the web UI."
    ),
)
@click.option(
    "--preset",
    type=click.Choice(sorted(_VALID_PRESETS)),
    default=None,
    help=(
        "Apply a preset bundle (minimal | english | korean) of embedding, "
        "reranker, tokenizer, and namespace defaults. Without this flag, the "
        "interactive picker asks at startup; `mm init --non-interactive` alone "
        "behaves as `--preset minimal --non-interactive`. Mutually exclusive "
        "with --advanced."
    ),
)
@click.option(
    "--advanced",
    is_flag=True,
    default=False,
    help=(
        "Force the full 10-step wizard (skip the preset picker). Useful for "
        "fine-grained control over every step. Mutually exclusive with --preset."
    ),
)
def init(
    non_interactive: bool,
    legacy_yes: bool,
    provider: str | None,
    model: str | None,
    memory_dir: str | None,
    db_path: str | None,
    namespace: str | None,
    auto_ns: bool,
    top_k: int | None,
    tokenizer: str | None,
    decay: bool,
    api_key: str | None,
    mcp_mode: str | None,
    include_providers: tuple[str, ...],
    fresh: bool,
    preset: str | None,
    advanced: bool,
) -> None:
    """Set up memtomem with an interactive wizard."""
    click.echo()
    click.secho("  memtomem init", fg="cyan", bold=True)
    click.secho("  ─────────────", fg="cyan")
    click.echo()

    # Build the install-context profile once at entry — every downstream
    # decision (run_prefix, missing-extras hint, summary mismatch banner,
    # MCP server command) reads from state["_profile"] directly. #368
    # dropped the parallel legacy state keys and the follow-up removed
    # the _get_or_build_profile back-compat shim, so there is exactly one
    # place to land a new install-context judgment.
    profile = _runtime_profile()
    # `non_interactive` is seeded here, not only at the assignment further down: the
    # scripted refusal and the embedding step read it through `_extra_install_hint`
    # before that line runs.
    state: dict = {"_profile": profile, "non_interactive": non_interactive}

    if profile.cwd_install_type == "source":
        click.secho("  Detected: source install", fg="blue")
        click.echo(f"  Source directory: {scrub_text(str(profile.cwd_install_dir))}")
        click.echo()
    elif profile.cwd_install_type == "project":
        click.secho("  Detected: project install", fg="blue")
        click.echo(f"  Project directory: {scrub_text(str(profile.cwd_install_dir))}")
        click.echo()
    elif profile.mm_binary_origin == "uvx":
        click.secho("  Detected: uvx (ephemeral) install", fg="blue")
        click.echo()

    if legacy_yes:
        # #1616/#1631 stage 3 (v0.5.0): `-y` no longer implies
        # --non-interactive. It is accepted and ignored: unlike other `mm`
        # commands, init does not let -y answer its prompts (the OpenAI
        # egress confirmation must be answered by a person).
        # The notice stays (rather than going silent) because the flip is
        # breaking for `-y`-only scripts: they now get the wizard, and a
        # script that reached here in 0.4.x needs to be told why.
        click.secho(
            "  Note: `-y` is accepted but ignored on `mm init` — it no longer "
            "implies --non-interactive (deprecated through 0.4.x, changed in "
            "0.5.0) and does not answer `mm init`'s prompts; use "
            "--non-interactive in scripts. (#1631)",
            fg="yellow",
            err=True,
        )

    if preset and advanced:
        raise click.UsageError("--preset and --advanced are mutually exclusive")

    # Before any step writes a directory or a config file (#2946).
    if namespace is not None:
        try:
            validate_default_namespace_write(namespace)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="'--namespace'") from exc
    # Storage refuses a `file:` sqlite_path (#3977): refuse it here, before it is saved
    # and before any branch runs a step (#4012).
    if db_path is not None and _file_uri_db_path(db_path):
        from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

        raise click.BadParameter(FILE_URI_STORE_REFUSAL, param_hint="'--db-path'")
    # The non-interactive and --preset branches save the generated default when
    # --db-path is absent (#4022); --non-interactive wins over --advanced. The
    # picker checks it after a preset is chosen, and Advanced asks for the path.
    state["_db_path_flag"] = db_path is not None
    if db_path is None and (non_interactive or preset is not None):
        refusal = _default_db_path_refusal()
        if refusal is not None:
            raise click.UsageError(refusal)

    # Explicit requests are checked before wizard steps can create memory
    # directories or settings. --mcp skip / kimi do not inspect Claude.
    if mcp_mode in ("claude", "json", "plugin"):
        _preflight_mcp_choice(_MCP_MODE_CHOICES[mcp_mode])
    # Before any branch runs its steps, so `_step_mcp` does not ask a question whose
    # answer the flag would discard: the picker branch applies the preset-field flags
    # only after its steps, and the Advanced paths do not apply them at all (#3515).
    if mcp_mode is not None:
        state["mcp_choice"] = _MCP_MODE_CHOICES[mcp_mode]

    advanced_steps = [
        _step_embedding,
        _step_reranker,
        _step_memory_dir,
        _step_provider_dirs,
        _step_storage,
        _step_namespace,
        _step_search,
        _step_language,
        _step_settings,
        _step_mcp,
    ]

    # #1631: every branch below except ``non_interactive`` runs wizard steps
    # that read stdin. Without a terminal those steps take EOF, which
    # ``run_steps`` reports as a user cancellation — an exit-0 no-op that
    # tells a script it succeeded while writing nothing. Refuse once, here,
    # rather than per-branch: `--preset X` and `--advanced` are as scripted
    # a spelling as the default picker, and before the `-y` flip a
    # `-y --preset X` caller reached the scripted path instead of this.
    if not non_interactive and not _isatty():
        raise click.UsageError(
            "Non-interactive terminal detected. Pass --non-interactive "
            "(optionally with --preset <name>)."
        )

    _validate_env_config()

    if non_interactive:
        # `mm init --non-interactive` alone behaves as `--preset minimal
        # --non-interactive`; minimal's defaults match the previous
        # non-interactive block's (provider="none", no rerank, unicode61,
        # auto_ns=False, top_k=10). Explicit flags then override the preset
        # baseline, preserving the prior `-y --provider onnx --model X`
        # contract.
        if preset is None:
            # #1616: skipping the wizard silently selects a materially
            # weaker setup than the wizard's default (english). Say so
            # loudly — on stderr, so scripted stdout parsing is unaffected.
            click.secho(
                "  Note: --non-interactive without --preset applies the "
                "'minimal' preset (BM25 keyword search only, no embeddings); "
                "the interactive wizard defaults to 'english' when the onnx extra "
                "is installed and to 'minimal' otherwise. Pass --preset "
                "minimal|english|korean to choose explicitly, or run "
                "`mm init` for the wizard.",
                fg="yellow",
                err=True,
            )
        effective_preset = preset or "minimal"
        _apply_preset(state, effective_preset)
        _override_from_flags(
            state,
            provider=provider,
            model=model,
            tokenizer=tokenizer,
            memory_dir=memory_dir,
            db_path=db_path,
            namespace=namespace,
            auto_ns=auto_ns,
            top_k=top_k,
            decay=decay,
            api_key=api_key,
            mcp_mode=mcp_mode,
        )
        if "memory_dir" not in state:
            state["memory_dir"] = "~/memories"
        if "mcp_choice" not in state:
            state["mcp_choice"] = 3  # skip — scripted runs don't touch editor configs

        _resolve_provider_dirs_non_interactive(state, effective_preset, include_providers)

        # #396: fail loudly when the requested provider / tokenizer needs an
        # extra that isn't importable. Previously the scripted path silently wrote the
        # config and the mismatch surfaced only at runtime (e.g. `mm index`
        # would enter degraded mode for onnx without fastembed). Scripted
        # workflows prefer a non-zero exit here over a stale config.
        # Interactive paths keep their warn-and-continue semantics below.
        #
        # Gate runs BEFORE any disk side effect (memory_dir mkdir, config
        # write) so a refused -y leaves the filesystem untouched. The earlier
        # mkdir-then-gate ordering left ``~/memories`` behind on rejected runs.
        #
        # A checkout whose environment uv names but has not created yet has nothing
        # to check: the config is written, and the summary prints the sync line,
        # preceded by the extras the config needs (always for a project; for a
        # source checkout when its root does not show them requested). Refusing
        # here would block "init, then sync" scripts in every fresh checkout (#3523).
        missing: list[str] = []
        unchecked: str | None = None
        if not _workspace_needs_sync(state):
            missing, unchecked = _check_extras(state)
        if unchecked is not None:
            # Not checked is not "installed": refuse a config that needs a
            # required extra nobody could verify. One that needs none passes.
            unverified = [
                x for x in _extras_needed(state) if x in _REQUIRED_EXTRAS_FOR_NON_INTERACTIVE
            ]
            if unverified:
                raise click.ClickException(
                    f"Cannot check the extras `mm init --non-interactive` needs "
                    f"({', '.join(unverified)}): {scrub_text(unchecked)}.\n"
                    f"  Or drop the flag(s) that require them "
                    f"(e.g. --provider none, --tokenizer unicode61)."
                )
        required = [x for x in missing if x in _REQUIRED_EXTRAS_FOR_NON_INTERACTIVE]
        if required:
            if _extra_hint_target(state) == "uvx":
                # A uvx run is re-run with the extras rather than installed into.
                # The run's own arguments are not echoed; they can hold a key.
                recovery = f"Re-run with the extras: {_extra_install_hint(required, state)}"
            else:
                recovery = f"Install first: {_extra_install_hint(required, state)}"
            raise click.ClickException(
                f"Missing required extras for `mm init --non-interactive`: "
                f"{', '.join(required)}.\n"
                f"  {recovery}\n"
                f"  Or drop the flag(s) that require them "
                f"(e.g. --provider none, --tokenizer unicode61)."
            )

        memory_path = Path(state["memory_dir"]).expanduser()
        if not memory_path.exists():
            state["_scripted_memory_dir"] = state["memory_dir"]
    elif advanced:
        run_steps(advanced_steps, state)
    elif preset:
        _apply_preset(state, preset)
        _override_from_flags(
            state,
            provider=provider,
            model=model,
            tokenizer=tokenizer,
            memory_dir=memory_dir,
            db_path=db_path,
            namespace=namespace,
            auto_ns=auto_ns,
            top_k=top_k,
            decay=decay,
            api_key=api_key,
            mcp_mode=mcp_mode,
        )
        run_steps([_step_memory_dir, _step_provider_dirs_auto, _step_mcp], state)
    else:
        # Default interactive path: show the preset picker, dispatch on choice.
        # (The non-TTY refusal is hoisted above, shared with the other
        # interactive branches.)
        # Combine the picker with its follow-up steps in ONE run_steps call so
        # "b" at ``_step_memory_dir`` navigates back to the picker (#371). The
        # previous split ran picker alone in a separate call, which left
        # memory_dir as step-0 of a second run_steps where "b" was a no-op.
        # ``_step_preset_picker`` applies the preset inline on a non-advanced
        # choice, and raises ``_AdvancedSelected`` to break out to the full
        # 10-step wizard below.
        try:
            run_steps(
                [_step_preset_picker, _step_memory_dir, _step_provider_dirs_auto, _step_mcp],
                state,
            )
        except _AdvancedSelected:
            run_steps(advanced_steps, state)
        else:
            # The preset-field overrides apply only to the preset branch —
            # advanced prompts for every field interactively, so there's no
            # preset baseline to override there. `--mcp` is set before the
            # steps run, in every branch.
            _override_from_flags(
                state,
                provider=provider,
                model=model,
                tokenizer=tokenizer,
                memory_dir=memory_dir,
                db_path=db_path,
                namespace=namespace,
                auto_ns=auto_ns,
                top_k=top_k,
                decay=decay,
                api_key=api_key,
                mcp_mode=mcp_mode,
            )

    state["non_interactive"] = non_interactive
    _fall_back_when_model_unavailable(state)
    previous_fts = _previous_fts_target()
    _write_config_and_summary(
        state,
        fresh=fresh,
        after_config_save=lambda: _reconcile_indexes(state, previous_fts),
    )
