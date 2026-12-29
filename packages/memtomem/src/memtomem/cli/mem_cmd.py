"""CLI: ``mm mem`` subcommand group.

ADR-0011 follow-up (issue #885). ``mm mem rescan`` re-runs the LTM trust-
boundary content scan over already-stored chunks so a deployment can audit
``project_shared`` content against the current ``DEFAULT_PATTERNS`` without
re-embedding or recreating chunks. The rescan is **privacy-only** by design:
chunk identity, content, validity windows, and access stats are not
touched. Quarantine / soft-delete is a v2 concern (issue #885 follow-up).

Issue #934 (ADR-0011 / ADR-0016 follow-up) wires the three-tier model
into the rescan: ``--scope=project_shared`` / ``--scope=project_local``
require a project context (``.git`` or ``pyproject.toml`` marker) so the
audit cannot accidentally walk chunks owned by an unrelated project in
the same SQLite database. ``--scope=user`` stays global by design.

``mm add`` / ``mm recall`` intentionally remain top-level CLI commands —
folding them into ``mm mem`` is a separate UX migration tracked outside
this issue.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import stat
import subprocess  # nosec B404
from dataclasses import asdict, dataclass
from itertools import chain, islice
from pathlib import Path
from collections.abc import Iterator
from typing import cast, get_args

import click

from memtomem.cli._errors import exit_json_failure, raise_cli_error

from memtomem import config as _config
from memtomem import privacy
from memtomem._runtime_paths import _hint_quote
from memtomem.cli.context_cmd import (
    GITIGNORE_IS_LINK,
    _append_gitignore_marker,
    _find_project_root,
    _read_regular_file_nofollow,
    gitignore_marker_state,
)
from memtomem.config import (
    TargetScope,
    canonical_project_tier_dir,
    environment_without_indexing_fields,
    inspect_project_memory_dir,
    register_project_memory_dir,
)
from memtomem.errors import ConfigError
from memtomem.memory_scope import (
    ENTRY_FILES_LAYOUT,
    SHARED_MEMORY_MARKER,
    MemoryScopeError,
    ProjectEntryRelinked,
    is_entry_file,
    is_retired_entry,
    project_tier_dir,
    project_uses_entry_files,
    relinked_project_entry,
    resolve_project_tier_write_dir,
    retired_entry_text,
    shared_memory_marker_path,
)


_MEMORY_SCOPE_CHOICES = list(get_args(TargetScope))


def _iter_audit_files_fail_closed(root: Path) -> Iterator[Path]:
    """Yield regular non-symlink files and propagate every walk/stat error."""
    for entry in sorted(root.iterdir()):
        entry_stat = entry.lstat()
        if stat.S_ISLNK(entry_stat.st_mode):
            continue
        if stat.S_ISDIR(entry_stat.st_mode):
            yield from _iter_audit_files_fail_closed(entry)
        elif stat.S_ISREG(entry_stat.st_mode):
            yield entry


@click.group("mem")
def mem() -> None:
    """Audit, inspect, and set up stored memories."""


def _resolve_source_filter(source: str) -> tuple[Path | None, Path | None]:
    """Resolve a user-supplied ``--source`` to (exact, prefix) filters.

    Component-aware, normalized. Per the plan: cwd-relative resolve →
    file becomes ``source_exact``, directory becomes ``source_prefix``,
    nonexistent path is a hard fail. No fuzzy / substring matching.
    """
    resolved = (Path.cwd() / source).resolve(strict=False)
    if not resolved.exists():
        raise click.BadParameter(
            f"--source path does not exist: {resolved}",
            param_hint="--source",
        )
    if resolved.is_file():
        return resolved, None
    if resolved.is_dir():
        return None, resolved
    raise click.BadParameter(
        f"--source is not a file or directory: {resolved}",
        param_hint="--source",
    )


def _has_project_marker(root: Path) -> bool:
    return (root / ".git").exists() or (root / "pyproject.toml").exists()


def _no_project_root_message(root: Path) -> str:
    return (
        f"mm mem init requires a project root (with .git or pyproject.toml); "
        f"none found at or above {root}. Run `git init` first."
    )


def _no_git_repo_message(root: Path) -> str:
    return (
        f"--scope=project_local needs a git repository at {root} so the "
        "draft tier stays gitignored; without one a later `git init` "
        "would start tracking it. Run `git init` first, then re-run "
        "(or use --scope=project_shared for a git-tracked tier)."
    )


def _gitignore_link_message() -> str:
    return (
        f"{ProjectEntryRelinked('.gitignore')} Aborting before registration so "
        "the project_local tier is never registered without git protection."
    )


def _gitignore_not_regular_message(root: Path) -> str:
    return (
        f"{root / '.gitignore'} is not a regular file. Aborting before registration so "
        "the project_local tier is never registered without git protection."
    )


def _gitignore_unreadable_message(root: Path) -> str:
    return (
        f"{root / '.gitignore'} cannot be read as UTF-8 text. Aborting before registration so "
        "the project_local tier is never registered without git protection."
    )


def _entry_files_need_git_message(root: Path) -> str:
    return (
        f"--entry-files sets up memory that is shared through git, and {root} is not a git "
        "repository. Run `git init` first."
    )


def _tier_not_directory_message(root: Path, blocker: str) -> str:
    return f"{root / blocker} is not a directory."


# The variables that name a repository for Git. A caller inside a Git hook has the hook's
# repository in them; the question is about the project at the root, so they are dropped.
_GIT_REPOSITORY_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
_GIT_CHECK_TIMEOUT_S = 20


def _unset_git_variables_note(*, plural: bool = False) -> str:
    named = [name for name in _GIT_REPOSITORY_VARIABLES if name in os.environ]
    if not named:
        return ""
    pronoun = "them" if plural else "it"
    return f" Run {pronoun} with {', '.join(named)} unset: the check above was made without them."


def _tier_not_ignored_message(root: Path, tier: str) -> str:
    message = (
        f"Git does not report {tier}/ under {root} as ignored, which the project_local tier "
        "needs before it is registered, because files written there may then be staged. "
        "Aborting before registration; this run did not change the registration, and the "
        "tier directory may still be there. "
        f"If `.memtomem/*.local/` is not in {root}/.gitignore, add it (a rule that only matches "
        "files inside the directory does not count). If it is there, a file under the tier may "
        "already be tracked or a later `!` rule may bring the directory back: from "
        f"{root}, `git check-ignore -v -n -- {tier}` names the matching rule if there is one, "
        f"and `git ls-files -- {tier}` lists tracked files."
    )
    return message + _unset_git_variables_note(plural=True)


def _tier_tracked_alias_message(root: Path, tier: str, tier_parent: str) -> str:
    message = (
        f"Git already tracks files under another spelling of {tier}/. "
        "Aborting before registration. This run did not change the registration. "
        f"From {root}, review `git --icase-pathspecs ls-files -- {tier_parent}` "
        "and stop tracking any local notes before retrying."
    )
    return message + _unset_git_variables_note()


def _git_unanswered_message(tier: str, cause: str) -> str:
    return (
        f"could not ask Git whether {tier}/ is ignored ({cause}). Aborting before registration "
        "because Git's answer could not be obtained; this run did not change the registration."
    )


_WIN_RESERVED_CHARS = frozenset(
    {chr(i) for i in range(32)} | {'"', "*", ":", "<", ">", "?", "|", "/", "\\"}
)
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{c}" for c in "123456789\xb9\xb2\xb3"}
    | {f"LPT{c}" for c in "123456789\xb9\xb2\xb3"}
)

# The longest name NTFS, APFS and HFS+ hold, in UTF-16 units; Linux limits are
# lower. Measured on the name, because ENAMETOOLONG can also mean that the whole
# path is too long, which says nothing about the name.
_MAX_COMPONENT_UTF16_UNITS = 255
_ERROR_INVALID_NAME = 123


def _is_windows_reserved_filename(component: str) -> bool:
    """True when *component* is a Windows reserved device name, stream syntax, or invalid chars.

    A trailing dot or space is not a reason: Win32 strips them, so such a name can
    open the tier itself and has to be compared.
    """
    if _WIN_RESERVED_CHARS.intersection(component):
        return True
    return component.partition(".")[0].rstrip(" ").upper() in _WIN_RESERVED_NAMES


def _is_single_native_filename(component: str) -> bool:
    """Is *component* a single relative filename on the current platform?

    An index written on POSIX can hold literal backslashes (such as ``\\\\server\\share``),
    drive-prefixed names, Windows reserved device names (``NUL``, ``CON.txt``, ``COM1``), or
    NTFS stream syntax (``file:stream``). Reject anything that is not one plain relative
    component before touching the filesystem.
    """
    if not component or component in (".", "..") or "\0" in component:
        return False
    if os.sep in component or (os.altsep is not None and os.altsep in component):
        return False
    # Win32 strips trailing dots and spaces, so they do not count as length.
    name = component.rstrip(". ") if os.name == "nt" else component
    if len(name.encode("utf-16-le", "surrogatepass")) // 2 > _MAX_COMPONENT_UTF16_UNITS:
        return False
    if os.name == "nt" and _is_windows_reserved_filename(component):
        return False
    candidate = Path(component)
    return not candidate.drive and not candidate.anchor and candidate.parts == (component,)


def _lstat_if_representable(path: Path) -> os.stat_result | None:
    """Return ``path.lstat()``, or ``None`` when the name is absent or invalid here.

    Only errors about the name itself count. Any other error leaves the
    comparison open, so it propagates and init refuses: the entry could still be
    the tier.
    """
    try:
        return path.lstat()
    except (FileNotFoundError, UnicodeEncodeError):
        return None
    except OSError as exc:
        if exc.errno == errno.EILSEQ or getattr(exc, "winerror", None) == _ERROR_INVALID_NAME:
            return None
        raise


def _indexed_tier_alias(root: Path, tier: str, listing: bytes) -> bool:
    """Does a tracked path use another spelling of the same tier directory?"""
    parts = tier.split("/")
    seen: set[tuple[bytes, ...]] = set()
    for entry in listing.split(b"\0"):
        # Compare the tier prefix only. The note may be nested or gone from disk.
        fields = entry.split(b"/", len(parts))
        spelling = tuple(fields[:-1])
        if len(spelling) != len(parts) or spelling in seen:
            continue
        seen.add(spelling)
        decoded = tuple(os.fsdecode(raw) for raw in spelling)
        if not all(_is_single_native_filename(component) for component in decoded):
            continue
        # Check each component without following links. A distinct directory
        # replaced by a symlink is a different index entry, even if it now
        # points to the tier. Git does not traverse that link when staging.
        parent = root
        for name, component in zip(parts, decoded, strict=True):
            directory = parent / name
            expected = directory.lstat()
            actual = _lstat_if_representable(parent / component)
            if actual is None or not stat.S_ISDIR(actual.st_mode):
                break
            if not os.path.samestat(expected, actual):
                break
            parent = directory
        else:
            return True
    return False


def _git_failure(result: subprocess.CompletedProcess[bytes]) -> str:
    cause = f"git exited with status {result.returncode}"
    stderr = result.stderr.decode("utf-8", errors="replace").strip()
    if stderr:
        cause += f": {stderr}"
    return cause


def _require_local_tier_ignored(root: Path) -> None:
    """Abort unless Git reports the project_local tier directory under *root* as ignored.

    The ``.gitignore`` marker comment says what ``mm`` wrote once, not what Git does now: a
    file that lost the pattern lines under the comment, a later ``!`` rule, or a file of the
    tier already in the index all leave the tier stageable. So the answer comes from
    ``git check-ignore`` on the directory itself, which has to exist (the caller creates it
    first) and is named without a trailing slash. An answer Git cannot give — no ``git``, a
    ``.git`` it does not accept, a timeout — is a refusal too.

    An empty ``.git`` in a nested project can make Git answer for the parent repository.
    ``core.worktree`` can also point elsewhere. Only accept an "ignored" answer if Git's
    working tree is the project root itself (#3889).

    On a case-insensitive filesystem Git can still track a note under another
    spelling of the ignored tier. Check the index before registering (#3888).

    The caller's ``GIT_DIR``, ``GIT_WORK_TREE``, ``GIT_COMMON_DIR`` and ``GIT_INDEX_FILE``
    are dropped; its other Git configuration, including settings injected through
    ``GIT_CONFIG_COUNT``, is Git's view of the repository and stays.
    """
    tier_dir = project_tier_dir("project_local", root)
    tier = tier_dir.relative_to(root).as_posix()
    tier_parent = tier_dir.parent.relative_to(root).as_posix()
    git = shutil.which("git")
    if git is None:
        raise click.ClickException(_git_unanswered_message(tier, "git was not found on PATH"))
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPOSITORY_VARIABLES}

    def run_git(*args: str) -> subprocess.CompletedProcess[bytes]:
        # The root goes to ``git -C``, not to ``cwd=``: ``which`` may return a relative path
        # (a relative ``PATH`` entry), which only names the file it found from the current
        # directory. With ``cwd=root`` it would name a file under the project instead.
        try:
            return subprocess.run(  # nosec B603
                [git, "-C", str(root), *args],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_GIT_CHECK_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise click.ClickException(
                _git_unanswered_message(tier, f"no answer within {_GIT_CHECK_TIMEOUT_S} s")
            ) from exc
        except OSError as exc:
            raise click.ClickException(
                _git_unanswered_message(tier, f"{type(exc).__name__}: {exc}")
            ) from exc

    result = run_git("check-ignore", "--quiet", "--", tier)
    if result.returncode == 1:
        raise click.ClickException(_tier_not_ignored_message(root, tier))
    if result.returncode != 0:
        raise click.ClickException(_git_unanswered_message(tier, _git_failure(result)))

    result = run_git("rev-parse", "--show-toplevel")
    if result.returncode != 0:
        raise click.ClickException(_git_unanswered_message(tier, _git_failure(result)))

    # Git prints an absolute path followed by one LF. Other whitespace belongs to the name.
    try:
        top = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
        if not top.is_absolute():
            raise ValueError("git rev-parse --show-toplevel did not return an absolute path")
        same = root.samefile(top)
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            _git_unanswered_message(tier, f"could not verify Git's working tree: {exc}")
        ) from exc
    if not same:
        raise click.ClickException(
            f"Git answered for the working tree at {top}, not for the project root {root}. "
            "Check the project's .git and core.worktree settings. Aborting before registration. "
            "This run did not change the registration."
        )

    # List tracked files under ``.memtomem`` rather than ``.memtomem/memories.local``:
    # Git's ``--icase-pathspecs`` folds ASCII case only, so it misses Unicode aliases of
    # ``memories.local`` such as ``memorieſ.local`` (U+017F) on APFS. No letter of
    # ``.memtomem`` has a non-ASCII case alias, so ASCII folding covers the parent while
    # ``_indexed_tier_alias`` decides by filesystem identity.
    result = run_git("--icase-pathspecs", "ls-files", "-z", "--", tier_parent)
    if result.returncode != 0:
        raise click.ClickException(_git_unanswered_message(tier, _git_failure(result)))
    try:
        tracked = _indexed_tier_alias(root, tier, result.stdout)
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            _git_unanswered_message(tier, f"could not compare indexed directories: {exc}")
        ) from exc
    if tracked:
        raise click.ClickException(_tier_tracked_alias_message(root, tier, tier_parent))


# ── ADR-0051: one file per write for a repository's shared memory ──

_ENTRY_FILES_MARKER_TEXT = json.dumps({"layout": ENTRY_FILES_LAYOUT, "version": 1}) + "\n"
_HEX_GLOB = "[0-9a-f]"
_DATE_GLOB = "-".join("[0-9]" * n for n in (4, 2, 2))
# (file at the project root, why, the rules). Every writer leaves a ``.<name>.lock``
# beside the file it wrote, so without the first rule each entry would add one to
# ``git status``. The second keeps a change that was made after a squash merge.
_ENTRY_FILES_RULES = (
    (
        ".gitignore",
        "# memtomem: lock files beside shared memory",
        (".memtomem/memories/**/.*.lock",),
    ),
    (
        ".gitattributes",
        "# memtomem: keep both sides when one entry file changed on two branches",
        # Entry files only, by the shape of their names. In a day file, which holds
        # many entries, the union interleaves them without a word.
        # The default namespace's, and any other's (``--{slug}-{digest}`` or ``--{digest}``).
        tuple(
            f".memtomem/memories/{_DATE_GLOB}/{_DATE_GLOB}{namespace}-{_HEX_GLOB * 12}.md merge=union"
            for namespace in ("", f"--{_HEX_GLOB * 16}", f"--*-{_HEX_GLOB * 16}")
        ),
    ),
)
# What earlier builds of this feature wrote; it covered day files too.
_WIDE_UNION_RULE = ".memtomem/memories/** merge=union"
_WIDE_UNION_COMMENTS = (
    "# memtomem: keep both sides when shared memory changed on two branches",
    "# memtomem: keep both sides' entries when a shared day file changed on two branches",
)


def _rule_file_bytes(root: Path, name: str) -> bytes:
    """``root / name`` as it is now, ``b""`` when it is missing. Refuses what cannot be appended to."""
    if relinked_project_entry(root, Path(name), judge_leaf=True) is not None:
        raise click.ClickException(
            f"{ProjectEntryRelinked(name)} Aborting before anything was written."
        )
    try:
        data = _read_regular_file_nofollow(root / name)
    except FileNotFoundError:
        return b""
    except OSError as exc:
        raise click.ClickException(f"could not read {root / name}: {exc}") from exc
    if data is None:
        raise click.ClickException(f"{root / name} is not a regular file.")
    return data


def _has_rule(data: bytes, rule: str) -> bool:
    return rule.encode() in (line.strip() for line in data.splitlines())


# What the rules are for, asked of Git about paths like the ones the writers use.
# One of each shape a name can have: the default namespace, one with a readable part,
# and one without.
_SAMPLE_STEMS = tuple(f"2000-01-01{ns}" for ns in ("", f"--team-{'0' * 16}", f"--{'0' * 16}"))
_SAMPLE_ENTRIES = tuple(
    f".memtomem/memories/2000-01-01/{stem}-000000000000.md" for stem in _SAMPLE_STEMS
)
_SAMPLE_DAY_FILES = tuple(f".memtomem/memories/{stem}.md" for stem in _SAMPLE_STEMS)
#: How many files one ``git check-attr`` is asked about.
_GIT_CHECK_BATCH = 2000
_SAMPLE_LOCK = ".memtomem/memories/2000-01-01/.2000-01-01-000000000000.md.lock"


def _entry_files_state(root: Path) -> dict[str, bool]:
    """Which parts of the entry-files setup ``root`` has. Raises for one that cannot be used."""
    try:
        state = {SHARED_MEMORY_MARKER: project_uses_entry_files(root)}
    except MemoryScopeError as exc:
        raise click.ClickException(str(exc)) from exc
    for name, _why, rules in _ENTRY_FILES_RULES:
        data = _rule_file_bytes(root, name)
        state[name] = all(_has_rule(data, rule) for rule in rules) and not _has_rule(
            data, _WIDE_UNION_RULE
        )
    return state


def _without_wide_union(data: bytes) -> bytes:
    """``data`` without the rule, and its comment, that earlier builds wrote."""
    old = {row.encode() for row in (_WIDE_UNION_RULE, *_WIDE_UNION_COMMENTS)}
    return b"".join(row for row in data.splitlines(keepends=True) if row.strip() not in old)


def _entry_files_conflict(root: Path, state: dict[str, bool]) -> str | None:
    """What keeps the setup from working, as Git answers it, or that Git gave no answer.

    A rule that is written can still be overruled, by a later line or a file in a
    subdirectory. A rule ``state`` says is missing is not asked about: what Git
    does without it says nothing about the setup. That Git unions day files is
    looked for in any case: no rule of the setup would change it.
    """
    unasked = "could not ask Git whether the rules for shared memory take effect ({})."
    questions = [
        ("check-ignore", f".memtomem/{SHARED_MEMORY_MARKER}", False),
        *(("check-ignore", entry, False) for entry in _SAMPLE_ENTRIES),
    ]
    if state[".gitignore"]:
        questions.append(("check-ignore", _SAMPLE_LOCK, True))
    # The samples stand for the names to come. A rule can also cover some files that
    # are here already, such as those of one year.
    tier = root / ".memtomem" / "memories"
    entry = day = None
    try:
        here = (p for p in _iter_audit_files_fail_closed(tier) if p.suffix == ".md")
        paths = chain(
            (root / name for name in (*_SAMPLE_ENTRIES, *_SAMPLE_DAY_FILES)),
            here if tier.is_dir() else (),
        )
        while names := list(islice(paths, _GIT_CHECK_BATCH)):
            union = _merged_with_union(root, names)
            entry = entry or next((p for p in names if is_entry_file(p) and p not in union), None)
            day = day or next((p for p in names if not is_entry_file(p) and p in union), None)
    except OSError as exc:
        return unasked.format(exc)
    if day is not None and not _has_rule(
        _rule_file_bytes(root, ".gitattributes"), _WIDE_UNION_RULE
    ):
        return (
            "Git merges shared day files with `merge=union`, which mixes the entries of two "
            "branches without a conflict. Remove the rule that covers them; `git check-attr "
            f"merge -- {day.relative_to(root).as_posix()}` shows what Git uses."
        )
    if state[".gitattributes"] and entry is not None:
        return (
            "Git does not merge shared memory with `merge=union`. Another rule in a "
            ".gitattributes file, or in .git/info/attributes, overrules the one in "
            f".gitattributes. `git check-attr merge -- {entry.relative_to(root).as_posix()}` "
            "shows what Git uses."
        )
    for command, name, wanted in questions:
        try:
            answer = _ask_git(root, command, "--quiet", "--no-index", "--", name)
        except OSError as exc:
            return unasked.format(exc)
        if answer.returncode not in (0, 1):
            return unasked.format(_git_failure(answer))
        if (answer.returncode == 0) != wanted:
            what = (
                "Git does not ignore the lock files beside shared memory"
                if wanted
                else "Git ignores shared memory, so it would not be committed"
            )
            return f"{what}. `git check-ignore -v --no-index -- {name}` names the rule, if any."
    return None


def _write_entry_files_setup(root: Path) -> None:
    """Write what ``--entry-files`` adds and is missing, the marker last.

    Until the marker is there nothing changes, so a run that stops halfway, or
    that finds a rule in the way, leaves a repository that works as before.
    """
    from memtomem.context._atomic import atomic_write_bytes, atomic_write_text

    # Read again: another process may have changed the setup since the command's first check.
    state = _entry_files_state(root)
    if (conflict := _entry_files_conflict(root, state)) is not None:
        raise click.ClickException(
            f"{conflict} Fix that and run this again; the setup was not written."
        )
    try:
        for name, why, rules in _ENTRY_FILES_RULES:
            if state[name]:
                continue
            existing = _rule_file_bytes(root, name)
            if _has_rule(existing, _WIDE_UNION_RULE):
                existing = _without_wide_union(existing)
                atomic_write_bytes(root / name, existing)
                click.secho(f"  Removed `{_WIDE_UNION_RULE}` from {name}", fg="green")
            missing = [rule for rule in rules if not _has_rule(existing, rule)]
            if not missing:
                continue
            lead = ("" if existing.endswith(b"\n") else "\n") + "\n" if existing else ""
            with open(root / name, "ab") as fh:
                fh.write("\n".join([f"{lead}{why}", *missing, ""]).encode())
            for rule in missing:
                click.secho(f"  Added `{rule}` to {name}", fg="green")
        conflict = _entry_files_conflict(root, dict.fromkeys(state, True))
        if conflict is not None:
            raise click.ClickException(
                f"{conflict} Fix that and run this again; until then the setup is not complete."
            )
        if not state[SHARED_MEMORY_MARKER]:
            atomic_write_text(shared_memory_marker_path(root), _ENTRY_FILES_MARKER_TEXT)
            click.secho(f"  Wrote .memtomem/{SHARED_MEMORY_MARKER}", fg="green")
    except OSError as exc:
        raise click.ClickException(
            f"could not write the entry-files setup: {exc}. Aborting before registration."
        ) from exc
    if all(state.values()):
        click.echo("  One file per shared memory is already set up here.")
    else:
        click.echo(
            f"  Commit .memtomem/{SHARED_MEMORY_MARKER}, .gitignore and .gitattributes. After "
            "cloning, each teammate runs `mm mem init --scope project_shared` once."
        )


def _merged_with_union(root: Path, paths: list[Path]) -> set[Path]:
    """Those of ``paths`` that Git merges with ``merge=union``. ``OSError`` without an answer."""
    names = b"".join(os.fsencode(p.relative_to(root).as_posix()) + b"\0" for p in paths)
    answer = _ask_git(root, "check-attr", "-z", "--stdin", "merge", stdin=names)
    if answer.returncode != 0:
        raise OSError(_git_failure(answer))
    # ``path NUL attribute NUL value NUL``, for each path in turn.
    values = answer.stdout.split(b"\0")[2::3]
    if len(values) != len(paths):
        raise OSError("git check-attr did not answer for every file")
    return {p for p, value in zip(paths, values, strict=True) if value == b"union"}


def _ask_git(root: Path, *args: str, stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
    """What ``git -C root`` answers. ``OSError``, with the cause, when it cannot be asked."""
    git = shutil.which("git")
    if git is None:
        raise OSError("git was not found on PATH")
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPOSITORY_VARIABLES}
    try:
        return subprocess.run(  # nosec B603
            [git, "-C", str(root), *args],
            env=env,
            input=stdin,
            capture_output=True,
            timeout=_GIT_CHECK_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise OSError(f"no answer within {_GIT_CHECK_TIMEOUT_S} s") from None


def _keeps_entry_files(root: Path) -> bool:
    """Whether the registered tier is one of entry files, saying so when its marker is unusable."""
    try:
        return project_uses_entry_files(root)
    except MemoryScopeError as exc:
        click.secho(f"  Warning: {exc}", fg="yellow", err=True)
        return False


def _shared_texts(tier_dir: Path) -> Iterator[tuple[Path, str]]:
    """The tier's Markdown files as the index reads them: regular, up to its size limit, no link."""
    from memtomem.indexing.engine import _MAX_INDEX_FILE_BYTES
    from memtomem.indexing.redaction_exemption import indexer_text

    for path in sorted(tier_dir.rglob("*.md")):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_INDEX_FILE_BYTES:
            data = _read_regular_file_nofollow(path) or b""
            yield path, indexer_text(data, errors="replace")


def _shared_entries_on_disk(tier_dir: Path) -> int:
    """How many files with a memory the tier holds, for the note after a clone."""
    return sum(
        text.strip() != "" and not is_retired_entry(path, "project_shared", text)
        for path, text in _shared_texts(tier_dir)
    )


def _retired_with_text(tier_dir: Path) -> list[str]:
    """The replaced or deleted memories whose file still holds text, relative to the tier."""
    return [
        path.relative_to(tier_dir).as_posix()
        for path, text in _shared_texts(tier_dir)
        if is_retired_entry(path, "project_shared", text) and retired_entry_text(text)
    ]


_RETIRED_SHOWN = 20


def _echo_retired_with_text(tier_dir: Path) -> None:
    try:
        held = _retired_with_text(tier_dir)
    except OSError:
        return
    if not held:
        return
    click.echo(
        "  These replaced memories still hold text. It is not searched. It is either the earlier "
        "text, kept by a merge, or a change somebody on an older memtomem made at the same time. "
        "If you need it, save it again as a new memory:"
    )
    for name in held[:_RETIRED_SHOWN]:
        click.echo(f"    {tier_dir / name}")
    if len(held) > _RETIRED_SHOWN:
        click.echo(f"    and {len(held) - _RETIRED_SHOWN} more; --dry-run --json lists all")


def _echo_entries_to_index(tier_dir: Path, *, newly_registered: bool) -> None:
    """Name the command that brings the index in line with a tier of entry files.

    Registering a cloned tier does not index what it holds. In a tier that was
    registered before, the index can predate the marker, which came with a pull
    and changed no memory file: what it holds of replaced memories goes with the
    next pass.
    """
    try:
        count = _shared_entries_on_disk(tier_dir)
    except OSError:
        return
    if count or not newly_registered:
        files = "file from this repository still needs"
        if count > 1:
            files = "files from this repository still need"
        lead = (
            f"  {count} shared memory {files} indexing. Run:"
            if newly_registered
            else "  If the setup came with a pull, index the shared memories again, once:"
        )
        click.echo(f"{lead}\n    mm index {_hint_quote(tier_dir)}")


@dataclass
class _InitRefusal:
    reason: str
    message: str


@dataclass
class _InitReport:
    """``mm mem init --dry-run``: what is there now, not what a run will do.

    A field stays ``None`` when a refusal was found before it was looked at.
    """

    scope: str
    project_root: str
    config_path: str
    needs_confirmation: bool
    dry_run: bool = True
    config_dir_resolved: str | None = None
    tier_dir: str | None = None
    tier_dir_exists: bool | None = None
    registered: bool | None = None
    gitignore: str | None = None
    entry_files: dict[str, bool] | None = None
    replaced_with_text: list[str] | None = None
    ready: bool = False
    refusal: _InitRefusal | None = None

    def refuse(self, reason: str, message: str) -> _InitReport:
        self.refusal = _InitRefusal(reason, message)
        return self


def _non_directory_entry(root: Path, tier: Path) -> str | None:
    """The first of ``.memtomem`` and the tier that exists and is not a directory."""
    for entry in (tier.parent, tier):
        try:
            mode = os.lstat(entry).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(mode):
            return entry.relative_to(root).as_posix()
    return None


def _check_registration(tier_dir: Path) -> tuple[bool, str | None]:
    """Whether *tier_dir* is registered, and why ``mm mem init`` must refuse it, if it must.

    The configuration refuses a project root that overlaps a ``read_only_memory_dirs``
    entry, so registering one can keep memtomem from starting (#4525). Compared are the
    tier, also when it is registered already, and every other root the registration would
    newly save. Entries that a variable currently replaces count too: they apply again
    once it is unset. Roots config.json already holds are not this command's to judge.

    The registration read comes first. The loads after it are as tolerant as a start, and
    would take a config.json that does not parse for one that protects nothing. Raises
    what the reads raise.
    """
    from memtomem.config_signature import _build_config
    from memtomem.storage.sqlite_helpers import roots_overlap

    registration = inspect_project_memory_dir(tier_dir)
    tier = canonical_project_tier_dir(tier_dir)
    roots = registration.new_roots or (tier,)

    def refusal(protected: list[Path], protects: str) -> str | None:
        for root in roots:
            for entry in protected:
                if roots_overlap(root, entry):
                    # As text: WindowsPath equality folds case, and the registration keeps
                    # siblings that differ only in case apart (#4091).
                    copied = str(root) != str(tier)
                    named = f"{root}, which registering would save too," if copied else root
                    return (
                        f"{named} overlaps {entry}, which {protects}. A directory cannot "
                        "be both a project memory directory and read-only. Nothing was changed."
                    )
        return None

    in_use = _build_config(
        quiet=True, strict_overrides=False, validate_profile=False
    ).indexing.read_only_memory_dirs
    message = refusal(in_use, "read_only_memory_dirs protects")
    if message is not None:
        return registration.registered, message

    bare, variables = environment_without_indexing_fields(os.environ, {"read_only_memory_dirs"})
    if not variables:
        return registration.registered, None
    names = " and ".join(variables)
    try:
        hidden = _build_config(
            quiet=True, strict_overrides=False, validate_profile=False, _environ=bare
        ).indexing.read_only_memory_dirs
    except Exception as exc:
        raise click.ClickException(
            f"Nothing was changed. The environment sets read_only_memory_dirs through {names}, "
            f"and the saved configuration cannot be loaded without it: {exc}"
        ) from exc
    return registration.registered, refusal(
        hidden, f"the saved read_only_memory_dirs protects once {names} no longer replaces it"
    )


def _inspect_init(
    scope: TargetScope, *, needs_confirmation: bool, entry_files: bool = False
) -> _InitReport:
    """Report the state ``mm mem init`` would start from. Writes nothing.

    Looks in the order the command does and stops at the first refusal. Raises
    what reading the configuration raises.
    """
    root = _find_project_root()
    config_path = _config._override_path()
    report = _InitReport(
        scope=scope,
        project_root=str(root),
        config_path=str(config_path),
        needs_confirmation=needs_confirmation,
    )
    if not _has_project_marker(root):
        return report.refuse("no_project_root", _no_project_root_message(root))

    try:
        tier_dir = resolve_project_tier_write_dir(scope, root)
    except MemoryScopeError as exc:
        return report.refuse("tier_relinked", str(exc))
    report.tier_dir = str(tier_dir)

    if scope == "project_local":
        if not (root / ".git").exists():
            return report.refuse("no_git_repo", _no_git_repo_message(root))
        report.gitignore = gitignore_marker_state(root)
        if report.gitignore == "is_link":
            return report.refuse("gitignore_link", _gitignore_link_message())
        if report.gitignore == "not_regular":
            return report.refuse("gitignore_not_regular", _gitignore_not_regular_message(root))
        if report.gitignore == "unreadable":
            return report.refuse("gitignore_unreadable", _gitignore_unreadable_message(root))
    else:
        report.gitignore = "not_applicable"

    blocker = _non_directory_entry(root, project_tier_dir(scope, root))
    if blocker is not None:
        return report.refuse("tier_not_directory", _tier_not_directory_message(root, blocker))
    report.tier_dir_exists = tier_dir.is_dir()

    if entry_files:
        if not (root / ".git").exists():
            return report.refuse("no_git_repo", _entry_files_need_git_message(root))
        try:
            report.entry_files = _entry_files_state(root)
        except click.ClickException as exc:
            return report.refuse("entry_files_blocked", exc.message)
        conflict = _entry_files_conflict(root, report.entry_files)
        if conflict is not None:
            return report.refuse("entry_files_overruled", conflict)

    try:
        canonical_project_tier_dir(tier_dir)
    except ValueError as exc:
        return report.refuse("tier_path_invalid", str(exc))
    report.config_dir_resolved = str(config_path.parent.resolve())
    report.registered, protected = _check_registration(tier_dir)
    if protected is not None:
        return report.refuse("tier_protected", protected)

    report.ready = (
        not needs_confirmation
        and report.tier_dir_exists
        and report.registered
        and report.gitignore in ("present", "not_applicable")
        and all((report.entry_files or {}).values())
    )
    return report


def _echo_init_report(report: _InitReport, *, as_json: bool) -> None:
    if as_json:
        payload = asdict(report)
        if report.entry_files is None:
            # Only a run with --entry-files looks at it.
            del payload["entry_files"]
        if report.replaced_with_text is None:
            # Only a repository on entry files can have them.
            del payload["replaced_with_text"]
        click.echo(json.dumps(payload))
        return

    def show(value: object) -> str:
        if value is None:
            return "not checked"
        if isinstance(value, bool):
            return "yes" if value else "no"
        return str(value)

    click.echo("Dry run: nothing was changed. This reports the current state only.")
    for label, value in (
        ("Scope", report.scope),
        ("Project root", report.project_root),
        ("Tier directory", report.tier_dir),
        ("Tier directory exists", report.tier_dir_exists),
        ("Config file", report.config_path),
        ("Config directory resolves to", report.config_dir_resolved),
        ("Registered (a run would not add it)", report.registered),
        (".gitignore marker", report.gitignore),
        *(
            (f"Entry files: {name}", present)
            for name, present in (report.entry_files or {}).items()
        ),
        ("Needs confirmation", report.needs_confirmation),
        ("Ready", report.ready),
    ):
        click.echo(f"  {label}: {show(value)}")
    for name in report.replaced_with_text or ():
        click.echo(f"  Replaced, still holds text: {name}")
    if report.refusal is not None:
        click.echo(f"  Refusal ({report.refusal.reason}): {report.refusal.message}")


def _run_init_dry_run(
    scope: TargetScope,
    *,
    needs_confirmation: bool,
    as_json: bool,
    entry_files: bool = False,
) -> None:
    try:
        report = _inspect_init(
            scope, needs_confirmation=needs_confirmation, entry_files=entry_files
        )
        if (
            scope == "project_shared"
            and report.refusal is None
            and report.tier_dir_exists
            and _keeps_entry_files(Path(report.project_root))
        ):
            report.replaced_with_text = _retired_with_text(Path(cast(str, report.tier_dir)))
    except Exception as exc:  # any configuration read failure is the answer
        failure = click.ClickException(str(exc) or type(exc).__name__)
        if as_json:
            exit_json_failure(failure, shape="error")
        raise failure from exc
    _echo_init_report(report, as_json=as_json)


@mem.command("init")
@click.option(
    "--scope",
    type=click.Choice(["project_local", "project_shared"]),
    default="project_local",
    show_default=True,
    help=(
        "Memory tier to initialize. project_local writes to the gitignored "
        "<project>/.memtomem/memories.local/; project_shared writes to "
        "<project>/.memtomem/memories/ (files written there will be "
        "git-tracked) and requires --confirm-project-shared."
    ),
)
@click.option(
    "--confirm-project-shared",
    is_flag=True,
    default=False,
    help=(
        "Confirm initializing the project_shared tier: memories written "
        "there land in git-tracked files. Required (or answered "
        "interactively) when --scope=project_shared."
    ),
)
@click.option(
    "--entry-files",
    is_flag=True,
    default=False,
    help=(
        "With --scope=project_shared, set the repository up to keep one file per "
        "shared memory, so that memories two people save merge without a conflict: "
        "writes .memtomem/shared-memory.json and rules in .gitignore and "
        ".gitattributes, all to be committed."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help=(
        "Report the project root, tier, configuration and .gitignore state and "
        "write nothing. Runs neither project_local Git check; with --entry-files it asks "
        "Git about the rules that are there. Exits 0 when a report is printed, "
        "a refusal included."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="With --dry-run, print the report as one JSON object.",
)
def init_cmd(
    scope: str,
    confirm_project_shared: bool,
    entry_files: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Create and register the project memory tier for the current project.

    ADR-0011 project-tier writes (``mm add`` / MCP ``mem_add`` with
    ``scope=project_local|project_shared``) require the tier directory to
    be registered in ``IndexingConfig.project_memory_dirs`` — a deliberate
    trust gate so unregistered project trees are never silently picked up
    by the indexer. This command is the explicit opt-in: it creates
    ``<project>/.memtomem/memories[.local]`` and appends it to
    ``indexing.project_memory_dirs`` in ``~/.memtomem/config.json``
    (locked, atomic, idempotent). A tier that overlaps an
    ``indexing.read_only_memory_dirs`` entry is refused before anything is
    written.

    Registration is an explicit trust operation, so a real project root
    (``.git`` or ``pyproject.toml`` marker) is required — run ``git init``
    first in a scratch directory. For ``project_local`` the ``.gitignore``
    guard block is established *before* registration; a failed
    ``.gitignore`` write aborts so the local tier is never registered
    unprotected. Git is then asked (``git check-ignore``) whether the tier
    directory is ignored, and a run where it is not aborts before
    registration too, whatever the ``.gitignore`` says (a marker comment
    without its patterns, a ``!`` rule, a file of the tier already tracked).
    Git's working tree must also be the project root itself, and the Git
    index is checked for tracked files under another spelling of the tier
    directory that aliases it on the filesystem (such as a different case on
    a case-insensitive filesystem); a match aborts even when
    ``git check-ignore`` reports the tier as ignored. The index check
    inspects entries under ``.memtomem`` without following links, so it does
    not cover Windows 8.3 short names (such as ``MEMTOM~1``) or NTFS
    junctions pointing to the tier. Deliberately CLI-only:
    exposing registration over MCP would let the same principal the gate
    blocks self-authorize (#1700).

    ``--entry-files`` also commits the project to one file per shared memory
    (ADR-0051). It is safe to repeat, keeps what ``.gitignore`` and
    ``.gitattributes`` hold, and refuses a ``.memtomem/shared-memory.json`` it
    cannot read. A teammate runs the command without it: the committed file is
    enough, and registering a tier that came with a clone prints the command that
    indexes the memories already in it.

    ``--dry-run`` reports the current state and writes nothing. A later run
    checks everything again; one that reaches registration takes the config
    lock, so it creates ``~/.memtomem/.config.json.lock`` when absent, even
    when the report says ready. The ``.gitignore`` line says whether the marker text is in the
    file, not whether Git ignores the tier, and for ``project_local`` the dry run runs neither
    Git check (neither ``git check-ignore`` nor the index filesystem-alias check): it can report
    ready for a project where a run refuses for either reason. With ``--entry-files`` it does
    ask Git, and reports a rule that overrules the setup.
    """
    if as_json and not dry_run:
        raise click.UsageError("--json requires --dry-run.")
    if entry_files and scope != "project_shared":
        raise click.UsageError("--entry-files requires --scope project_shared.")
    if dry_run:
        _run_init_dry_run(
            cast(TargetScope, scope),
            needs_confirmation=scope == "project_shared" and not confirm_project_shared,
            as_json=as_json,
            entry_files=entry_files,
        )
        return

    root = _find_project_root()
    if not _has_project_marker(root):
        raise click.ClickException(_no_project_root_message(root))

    # Gate B — same disclosure as ``mm context init --scope=project_shared``
    # (ADR-0011 §5). Registration only creates an empty directory, but it
    # authorizes future git-tracked writes, so confirm up front.
    if scope == "project_shared" and not confirm_project_shared:
        prompt = (
            f"\n--scope=project_shared: memories written under "
            f"{root}/.memtomem/memories/ will be git-tracked. Continue?"
        )
        if not click.confirm(prompt, default=False):
            raise click.Abort()

    # ADR-0011 §5 Gate B consent (#2306). After the block, not inside it:
    # the block runs only when the flag is absent, so an emit within it
    # would miss every ``--confirm-project-shared`` run.
    if scope == "project_shared":
        privacy.emit_project_shared_confirmation(
            surface="cli_mm_init",
            mechanism="flag" if confirm_project_shared else "prompt",
            action="init",
        )

    # Before the ``.gitignore`` block, the mkdir and the registration: a
    # linked tier names wherever the link points, another project's tier
    # among them, and registering it would authorize writes there (#3623).
    try:
        tier_dir = resolve_project_tier_write_dir(cast(TargetScope, scope), root)
    except MemoryScopeError as exc:
        raise click.ClickException(str(exc)) from exc

    # project_local: git protection FIRST, registration last. A
    # ``.gitignore`` is only meaningful inside a git working tree, so
    # requiring ``.git`` here is a hard gate — registering the draft tier in
    # a pyproject-only project would leave it exposed the moment the user
    # runs ``git init`` (the guard block was skipped, so the local memories
    # would be tracked). Refuse instead of warning-and-registering.
    if scope == "project_local":
        if not (root / ".git").exists():
            raise click.ClickException(_no_git_repo_message(root))
        gitignore_state = gitignore_marker_state(root)
        if gitignore_state == "is_link":
            raise click.ClickException(_gitignore_link_message())
        if gitignore_state == "not_regular":
            raise click.ClickException(_gitignore_not_regular_message(root))
        if gitignore_state == "unreadable":
            raise click.ClickException(_gitignore_unreadable_message(root))

    blocker = _non_directory_entry(root, project_tier_dir(cast(TargetScope, scope), root))
    if blocker is not None:
        raise click.ClickException(_tier_not_directory_message(root, blocker))

    if entry_files:
        if not (root / ".git").exists():
            raise click.ClickException(_entry_files_need_git_message(root))
        # Before the mkdir: a part that cannot be used refuses the whole run.
        conflict = _entry_files_conflict(root, _entry_files_state(root))
        if conflict is not None:
            raise click.ClickException(
                f"{conflict} Fix that and run this again; nothing was written."
            )

    # Before the first write to the project.
    try:
        _, protected = _check_registration(tier_dir)
    except click.ClickException:
        raise
    except Exception as exc:  # any configuration read failure, as in the dry run
        raise click.ClickException(str(exc) or type(exc).__name__) from exc
    if protected is not None:
        raise click.ClickException(protected)

    if scope == "project_local":
        try:
            wrote, msg = _append_gitignore_marker(root)
        except (OSError, UnicodeDecodeError) as exc:
            raise click.ClickException(
                f"could not append the .gitignore guard block at {root}/.gitignore: "
                f"{exc}. Aborting before registration so the project_local tier "
                "is never registered without git protection."
            ) from exc
        if msg == GITIGNORE_IS_LINK:
            raise click.ClickException(_gitignore_link_message())
        if msg == "no_git_repo_pyproject_only":
            raise click.ClickException(_no_git_repo_message(root))
        if msg == "no_project_signal":
            raise click.ClickException(_no_project_root_message(root))
        if wrote:
            click.secho(
                "  Appended .gitignore marker (.memtomem/*.local/, .memtomem/.staging/)",
                fg="green",
            )

    created = not tier_dir.exists()
    try:
        tier_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise click.ClickException(
            f"could not create {tier_dir}: {exc}. Aborting before registration."
        ) from exc
    if created:
        click.secho(f"  Created {tier_dir}", fg="green")

    # After the mkdir because Git is asked about the directory itself, and before the
    # registration so a tier Git would let be staged is never registered.
    if scope == "project_local":
        _require_local_tier_ignored(root)
    if entry_files:
        _write_entry_files_setup(root)

    try:
        newly_registered = register_project_memory_dir(tier_dir)
    except TimeoutError as exc:
        raise click.ClickException(
            "another process holds the config lock (~/.memtomem/config.json); retry in a moment."
        ) from exc
    except (ConfigError, ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    if newly_registered:
        click.secho(
            "  Registered in indexing.project_memory_dirs (~/.memtomem/config.json)",
            fg="green",
        )
        click.echo(
            f'  You can now run `mm add "..." --scope {scope}` from inside '
            f"{root}.\n"
            "  note: a running MCP server picks up the new tier on its next memory operation, "
            "and a running `mm web` the next time its page loads."
        )
    elif not created:
        click.echo(f"Already initialized: {tier_dir} exists and is registered. Nothing to do.")
    else:
        click.echo(f"  {tier_dir} was already registered; directory recreated.")
    if scope == "project_shared" and _keeps_entry_files(root):
        _echo_entries_to_index(tier_dir, newly_registered=newly_registered)
        _echo_retired_with_text(tier_dir)


@mem.command("rescan")
@click.option(
    "--scope",
    type=click.Choice(_MEMORY_SCOPE_CHOICES),
    required=True,
    help=(
        "Memory scope tier to audit. Required — there is no implicit default "
        "so audits are explicit and CI-readable. The value is forwarded to "
        "enforce_write_guard's scope= argument."
    ),
)
@click.option(
    "--source",
    type=str,
    default=None,
    help=(
        "Optional path filter. File: exact match. Directory: descendant "
        "prefix. Resolved against the current working directory. No "
        "fuzzy / substring matching."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit a machine-readable JSON report instead of human output.",
)
@click.option(
    "--quiet",
    "-q",
    is_flag=True,
    default=False,
    help="Suppress per-chunk lines in human output; only print the summary.",
)
def rescan_cmd(
    scope: TargetScope,
    source: str | None,
    as_json: bool,
    quiet: bool,
) -> None:
    """Re-run the privacy guard over stored chunks for ``--scope``.

    Read-only: no chunk is created, deleted, or re-embedded. The guard is
    invoked with ``record_outcome=False`` so the rescan does not double-
    count outcomes or emit bypass audit lines. Decision values reported
    in v1 are ``"pass"`` or ``"blocked"``; ``"bypassed"`` /
    ``"blocked_project_shared"`` cannot fire because v1 always passes
    ``force_unsafe=False``.

    Exit codes: 0 if no violations, 1 if any violation found.
    """
    source_exact: Path | None = None
    source_prefix: Path | None = None
    if source is not None:
        source_exact, source_prefix = _resolve_source_filter(source)

    # ADR-0011 / ADR-0016 / issue #934 cross-project isolation gate.
    # Project tiers must run from inside a real project so the audit
    # cannot accidentally walk chunks owned by a sibling project that
    # shares the same SQLite DB. Mirror ``mm context init --scope``'s
    # marker check at ``cli/context_cmd.py:737-748``.
    project_root: Path | None = None
    if scope != "user":
        root = _find_project_root()
        has_signal = (root / ".git").exists() or (root / "pyproject.toml").exists()
        if not has_signal:
            raise click.ClickException(
                f"--scope={scope} requires a project root (with .git or "
                "pyproject.toml). Use --scope=user from outside a project, "
                "or run from inside one."
            )
        project_root = root

    try:
        result = asyncio.run(
            _rescan(
                scope=scope,
                source_exact=source_exact,
                source_prefix=source_prefix,
                project_root=project_root,
            )
        )
    except Exception as exc:
        if as_json:
            exit_json_failure(exc, shape="error")
        raise_cli_error(exc)

    scanned, violations = result
    if as_json:
        payload = {
            "scope": scope,
            "scanned": scanned,
            "violations": violations,
        }
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if not quiet:
            click.echo(f"scanning {scanned} chunks in scope={scope}...")
            for v in violations:
                click.echo(
                    f"✗ {v['source']} chunk_id={v['chunk_id']} "
                    f"scope={v['scope']} (decision={v['decision']}, "
                    f"{len(v['hits'])} hit"
                    f"{'s' if len(v['hits']) != 1 else ''})"
                )
                for h in v["hits"]:
                    click.echo(
                        f"    - pattern_index={h['pattern_index']} "
                        f"span=[{h['span_start']},{h['span_end']}]"
                    )
        click.echo(
            f"Summary: {len(violations)} violation"
            f"{'s' if len(violations) != 1 else ''} / "
            f"{scanned} chunk{'s' if scanned != 1 else ''} scanned. "
            f"Exit {1 if violations else 0}."
        )

    if violations:
        # Exit code 1 communicated to CI / pre-commit.
        raise SystemExit(1)


@mem.command("rescan-files")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def rescan_files_cmd(as_json: bool) -> None:
    """Read-only privacy scan of historical imported/fetched/session files."""
    from memtomem.config import Mem2MemConfig, load_config_d, load_config_overrides

    cfg = Mem2MemConfig()
    load_config_d(cfg, quiet=True)
    # A privacy audit must not persist the legacy auto-discover migration.
    load_config_overrides(cfg, migrate=False)

    scanned = 0
    violations: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    seen: set[Path] = set()
    for root_raw in cfg.indexing.all_index_roots():
        root_candidate = Path(root_raw).expanduser()
        try:
            root = root_candidate.resolve()
        except OSError:
            errors.append({"path": str(root_candidate), "error": "root_resolution_failed"})
            continue
        for managed in ("_imported", "_fetched", "sessions"):
            base = root / managed
            try:
                base_stat = base.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                errors.append({"path": str(base), "error": "enumeration_failed"})
                continue
            if stat.S_ISLNK(base_stat.st_mode):
                errors.append({"path": str(base), "error": "base_symlink"})
                continue
            if not stat.S_ISDIR(base_stat.st_mode):
                continue
            try:
                base_resolved = base.resolve(strict=True)
                paths = list(_iter_audit_files_fail_closed(base))
            except OSError as exc:
                bad_path = Path(exc.filename) if exc.filename else base
                errors.append({"path": str(bad_path), "error": "enumeration_failed"})
                continue
            for path in paths:
                try:
                    resolved = path.resolve(strict=True)
                except OSError:
                    errors.append({"path": str(path), "error": "read_failed"})
                    continue
                if not resolved.is_relative_to(base_resolved):
                    errors.append({"path": str(path), "error": "containment_failed"})
                    continue
                if resolved in seen:
                    continue
                seen.add(resolved)
                try:
                    text = path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    errors.append({"path": str(path), "error": "read_failed"})
                    continue
                scanned += 1
                hits = privacy.scan(text)
                if hits:
                    violations.append(
                        {
                            "path": str(path),
                            "hits": len(hits),
                            "patterns": sorted({hit.pattern_index for hit in hits}),
                        }
                    )

    payload = {"scanned": scanned, "violations": violations, "errors": errors}
    if as_json:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for row in violations:
            click.echo(f"BLOCKED {row['path']} ({row['hits']} hit(s))")
        for row in errors:
            click.echo(f"ERROR {row['path']} ({row['error']})")
        click.echo(
            f"Summary: {len(violations)} violation(s), {len(errors)} read error(s), "
            f"{scanned} file(s) scanned; no files changed."
        )
    if violations or errors:
        raise SystemExit(1)


async def _rescan(
    *,
    scope: TargetScope,
    source_exact: Path | None,
    source_prefix: Path | None,
    project_root: Path | None,
) -> tuple[int, list[dict]]:
    from memtomem.cli._bootstrap import cli_components

    scanned = 0
    violations: list[dict] = []

    async with cli_components() as comp:
        async for row in comp.storage.iter_chunks_for_audit(
            scope=scope,
            source_exact=source_exact,
            source_prefix=source_prefix,
            project_root=project_root,
        ):
            scanned += 1
            guard = privacy.enforce_write_guard(
                row.content,
                surface="cli_mm_rescan",
                force_unsafe=False,
                scope=row.scope,
                audit_context={
                    "kind": "rescan",
                    "scope": row.scope,
                    "chunk_id": row.chunk_id,
                    "source": str(row.source),
                },
                record_outcome=False,
            )
            if guard.decision == "pass":
                continue
            violations.append(
                {
                    "chunk_id": row.chunk_id,
                    "source": str(row.source),
                    "scope": row.scope,
                    "decision": guard.decision,
                    "hits": [
                        {
                            "pattern_index": h.pattern_index,
                            "span_start": h.span[0],
                            "span_end": h.span[1],
                        }
                        for h in guard.hits
                    ],
                }
            )

    return scanned, violations


def _match_json_payload(match) -> dict[str, object]:
    return {
        "header_start_line": match.header_start_line,
        "header_end_line": match.header_end_line,
        "heading_line": match.heading_line,
        "heading": match.heading,
        "created": match.created,
        "tags": list(match.tags),
        "preceding_heading": match.preceding_heading,
        "changes_previous_chunk": match.has_preceding_content,
    }


def _match_context_note(match, *, tense: str) -> str:
    verb = "leaves" if tense == "preview" else "left"
    if match.preceding_heading:
        return f" ({verb} {match.preceding_heading})"
    if match.has_preceding_content:
        return f" ({verb} file preamble)"
    return ""


@mem.command("migrate-headers")
@click.argument("path", required=False, type=click.Path())
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    default=False,
    help=(
        "Rewrite matching files in place under locks and identity checks, then re-index. "
        "Without this flag, prints a preview and changes nothing."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit a structured JSON report instead of human-readable output.",
)
def migrate_headers_cmd(path: str | None, apply_: bool, as_json: bool) -> None:
    """Migrate pre-#2762 entry headers from above to directly under ``## `` headings.

    Before #2762, entries whose content started with a ``## `` heading were
    written with their ``> created:`` / ``> tags:`` blockquote above that
    heading, placing the header in the preceding section's chunk (or file
    preamble) and leaving the ``## `` section without tags or entry time.

    Preview is the default and writes nothing. Pass ``--apply`` to rewrite
    matching files in place and re-index them. Moving a header out of a
    preceding section changes that previous entry's chunk content, hash, and
    chunk ID upon re-indexing.
    """
    from memtomem.source_provenance import (
        ReadOnlySourceError,
        UnmanagedSourceError,
    )
    from memtomem.tools.header_migration import (
        MIGRATION_IMPACT_NOTE,
        apply_header_migrations,
        preview_header_migrations,
    )
    from memtomem.tools.memory_writer import SourcePathChangedError

    target_path = Path(path) if path is not None else None

    async def _run():
        if not apply_:
            from memtomem.config_signature import build_fresh_config
            from memtomem.embedding.noop import NoopEmbedder
            from memtomem.indexing.engine import IndexEngine

            config = build_fresh_config(
                migrate=False,
                strict_overrides=False,
                quiet=True,
                validate_profile=False,
            )
            engine = IndexEngine(storage=None, embedder=NoopEmbedder(), config=config.indexing)
            return preview_header_migrations(engine, target_path=target_path)

        from memtomem.cli._bootstrap import cli_components

        async with cli_components() as comp:
            return await apply_header_migrations(
                comp.index_engine, target_path=target_path, surface="cli"
            )

    try:
        try:
            report = asyncio.run(_run())
        except (
            FileNotFoundError,
            ValueError,
            ReadOnlySourceError,
            UnmanagedSourceError,
            SourcePathChangedError,
        ) as exc:
            raise click.ClickException(str(exc)) from exc
    except Exception as exc:
        if as_json:
            exit_json_failure(exc, shape="ok" if apply_ else "error")
        raise_cli_error(exc)

    if as_json:
        if not apply_:
            payload = {
                "applied": False,
                "scanned_files": report.scanned_files,
                "total_files": len(report.files),
                "total_entries": report.total_entries,
                "impact": MIGRATION_IMPACT_NOTE,
                "files": [
                    {
                        "path": str(f.path),
                        "entries": [_match_json_payload(m) for m in f.matches],
                    }
                    for f in report.files
                ],
                "errors": [{"path": str(e.path), "error": e.error} for e in report.errors],
            }
        else:
            payload = {
                "ok": not report.errors,
                "applied": True,
                "scanned_files": report.scanned_files,
                "total_files": len(report.files),
                "total_entries": report.total_entries,
                "skipped_clean": report.skipped_clean,
                "impact": MIGRATION_IMPACT_NOTE,
                "files": [
                    {
                        "path": str(f.path),
                        "entries_moved": f.entries_moved,
                        "indexed_chunks": f.indexed_chunks,
                        "deleted_chunks": f.deleted_chunks,
                        "warning": f.warning,
                        "entries": [_match_json_payload(m) for m in f.matches],
                    }
                    for f in report.files
                ],
                "errors": [{"path": str(e.path), "error": e.error} for e in report.errors],
            }
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
        if report.errors:
            raise SystemExit(1)
        return

    if not apply_:
        for f in report.files:
            click.echo(str(f.path))
            for m in f.matches:
                tags_part = f" tags={list(m.tags)}" if m.tags else ""
                note = _match_context_note(m, tense="preview")
                click.echo(
                    f"  line {m.header_start_line} -> under {m.heading} (line {m.heading_line}): "
                    f"created={m.created}{tags_part}{note}"
                )
        for err in report.errors:
            click.echo(f"ERROR {err.path}: {err.error}")
        if not report.files and not report.errors:
            click.echo(f"0 entries to migrate ({report.scanned_files} file(s) scanned).")
            return
        if report.files:
            noun = "entry" if report.total_entries == 1 else "entries"
            click.echo(
                f"\nSummary: {report.total_entries} {noun} across {len(report.files)} file(s) "
                f"would move ({report.scanned_files} scanned)."
            )
            click.echo(f"Note: {MIGRATION_IMPACT_NOTE}")
            click.echo(
                "Preview only — no files changed. Re-run with --apply to rewrite and re-index."
            )
        if report.errors:
            click.echo(f"Errors: {len(report.errors)} file(s) could not be scanned.")
            raise SystemExit(1)
        return

    for f in report.files:
        click.echo(
            f"{f.path}: moved {f.entries_moved} header(s), re-indexed {f.indexed_chunks} chunk(s)"
        )
        for m in f.matches:
            tags_part = f" tags={list(m.tags)}" if m.tags else ""
            note = _match_context_note(m, tense="apply")
            click.echo(f"  - {m.heading}: created={m.created}{tags_part}{note}")
        if f.warning:
            click.echo(f"  Warning: {f.warning}")
    for err in report.errors:
        click.echo(f"ERROR {err.path}: {err.error}")
    if not report.files and not report.errors:
        click.echo(f"0 entries to migrate ({report.scanned_files} file(s) scanned).")
        return
    if report.files:
        click.echo(
            f"\nSummary: moved {report.total_entries} header(s) across {len(report.files)} file(s)."
        )
        click.echo(f"Note: {MIGRATION_IMPACT_NOTE}")
    if report.errors:
        click.echo(f"Errors: {len(report.errors)} file(s) failed.")
        raise SystemExit(1)


def _register_shared_subcommands() -> None:
    from memtomem.cli.memory_doctor_cmd import memory_doctor

    mem.add_command(memory_doctor, "doctor")


_register_shared_subcommands()
