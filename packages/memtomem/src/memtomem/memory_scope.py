"""ADR-0011 memory scope → canonical directory resolver.

Single source of truth for the user / project_shared / project_local →
canonical memory directory mapping. Used by:

- CLI ``mm add`` (``cli/memory.py``)
- MCP ``mem_add`` / ``mem_batch_add`` (``server/tools/memory_crud.py``)
- ``mem_consolidate_apply`` summary writes (``server/tools/consolidation.py``)
- ``mm context memory-migrate`` (``cli/context_cmd.py``)

It also decides which file a write that names none goes to: a day file, or a
file of its own in a repository that opted in to entry files (ADR-0051).

Keeping the helper here (instead of inside ``cli/memory.py`` or
``server/tools/memory_crud.py``) avoids cross-importing CLI deps from
server code (and vice versa) when the same resolution is needed on
both surfaces.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import logging
import os
import re
import stat as stat_mod
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from memtomem.config import (
    TargetScope,
    _innermost_project_marker,
    classify_scope,
    resolve_registered_project_dir,
)
from memtomem.constants import InvalidNameError, validate_writable_namespace
from memtomem.errors import ConfigError
from memtomem.models import stored_namespace
from memtomem.storage.sqlite_helpers import resolve_path


logger = logging.getLogger(__name__)


DEFAULT_USER_MEMORY_DIR = Path("~/.memtomem/memories")

EMPTY_MEMORY_DIRS_ERROR = (
    "indexing.memory_dirs is empty — no memory directories configured. "
    "Run 'mm init' first or add a directory to ~/.memtomem/config.json."
)


class MemoryScopeError(ValueError):
    """Raised when scope → directory resolution cannot proceed.

    Surface-specific wrappers (``click.ClickException`` for the CLI,
    plain string error messages for MCP tool returns) catch and rewrap
    so each layer surfaces user-facing errors in its native vocabulary.
    """


class TargetTierUnknown(Exception):
    """Which registered tier owns a target could not be established.

    A configured directory or the target could not be resolved, or a registered
    tier and the target are spelled alike but differently (another case, another
    Unicode form) and the filesystem could not prove whether they are one
    directory. Refused rather than guessed: a guess of ``user`` is the bypass
    #3268 is about. The message names no path, since a configured one may be
    another project's.

    ``cause`` is the message without the advice for a caller that names its own
    target; a caller whose target is not the one the advice is about (the user
    base, #3981) words its own remedy around it.
    """

    def __init__(self, cause: str, remedy: str = "") -> None:
        super().__init__(f"{cause} {remedy}" if remedy else cause)
        self.cause = cause


_TIER_LEAVES = {"memories": "project_shared", "memories.local": "project_local"}


def _registered_root_tier(root: Path) -> str | None:
    """The tier a resolved registered root names by its innermost tier marker.

    The innermost ``<P>/.memtomem/<memories|memories.local>`` pair in the root's
    own components decides, with a non-empty ``<P>``, so a shared tier
    registered inside a local one is shared and a registered subdirectory of a
    tier is that tier. A root with no such pair names no tier.

    Pairs are found with case and Unicode form folded, so the innermost one is
    found however it is spelled. When that innermost pair is not spelled
    exactly, the root names a tier only on a filesystem that folds names, and
    stepping past it to an outer pair would read a shared tier as the local
    one around it: that is refused rather than decided.

    Raises:
        TargetTierUnknown: The innermost tier marker is spelled in another case
            or Unicode form.
    """
    parts = root.parts
    marker, leaves = _fold(".memtomem"), {_fold(leaf): leaf for leaf in _TIER_LEAVES}
    for i in range(len(parts) - 1, 1, -1):
        leaf = leaves.get(_fold(parts[i]))
        if leaf is None or _fold(parts[i - 1]) != marker or not Path(*parts[: i - 1]).name:
            continue
        if parts[i] == leaf and parts[i - 1] == ".memtomem":
            return _TIER_LEAVES[leaf]
        raise TargetTierUnknown(
            "A registered indexing.project_memory_dirs entry is spelled as a memory tier "
            "only in another case or Unicode form. Register the tier at its "
            "<project>/.memtomem/memories or memories.local path."
        )
    return None


def _fold(part: str) -> str:
    return unicodedata.normalize("NFC", part).casefold()


def _folded(path: Path) -> tuple[str, ...]:
    return tuple(_fold(part) for part in path.parts)


def _has_folded_tier_marker(path: Path) -> bool:
    """Whether ``path`` holds a ``<P>/.memtomem/<memories|memories.local>`` pair once folded.

    The pair, with a non-empty ``<P>``, that :func:`_registered_root_tier`
    looks for, found here with case and Unicode form folded and without I/O.
    A path that :func:`project_tier_owning` can place in a tier holds it: the
    owning root carries the pair and the path is that root, or under it, in
    some spelling.
    """
    parts = _folded(path)
    marker, leaves = _fold(".memtomem"), {_fold(leaf) for leaf in _TIER_LEAVES}
    return any(
        parts[i] in leaves and parts[i - 1] == marker and Path(*path.parts[: i - 1]).name
        for i in range(2, len(parts))
    )


def _same_directory(a: Path, b: Path) -> bool | None:
    """Whether two differently spelled paths name one directory entry.

    ``True`` or ``False`` only when the filesystem proves it. When exactly one
    of them exists they are two names: a filesystem that made them one would
    have both. ``None`` when neither exists, a ``stat`` fails for another
    reason, or the filesystem reports no inode (``st_ino == 0``) — no identity
    rather than a shared one, as ``sqlite_helpers._source_identity`` reads it.
    """
    infos: list[os.stat_result | None] = []
    for path in (a, b):
        try:
            infos.append(os.stat(path))
        except (FileNotFoundError, NotADirectoryError):
            infos.append(None)
        except (OSError, ValueError):
            return None
    first, second = infos
    if first is None and second is None:
        return None
    if first is None or second is None:
        return False
    if first.st_ino == 0 or second.st_ino == 0:
        return None
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


_UNRESOLVABLE_REGISTRY_CAUSE = (
    "An indexing.project_memory_dirs entry could not be resolved, so which "
    "memory tier the target is in is unknown."
)


def _resolved_roots(project_memory_dirs: Iterable[Path | str]) -> list[Path]:
    # A looping entry raises ``ProjectDirUnavailable``, a ``RuntimeError``, on
    # every Python (#3987); before, 3.13 kept its unopenable resolution here.
    try:
        return [resolve_registered_project_dir(d) for d in project_memory_dirs]
    except (OSError, RuntimeError, ValueError):
        raise TargetTierUnknown(_UNRESOLVABLE_REGISTRY_CAUSE) from None


def project_tier_owning(
    path: Path,
    project_memory_dirs: Iterable[Path | str],
    *,
    resolved_roots: Sequence[Path] | None = None,
) -> str | None:
    """The registered project tier that owns resolved ``path``, by directory, or ``None``.

    ``path`` and its ancestors are asked deepest first, so the most specific
    registered root decides. An ancestor is a registered root when it is spelled
    the same, component for component and case kept, or when the two are spelled
    alike once case and Unicode form are folded and the filesystem proves them
    one directory (#3268). Only a proven match decides; a match that cannot be
    proven either way raises, so an unproven deeper tier can never weaken the
    tier of a proven ancestor. The registered root's own tier marker names the
    tier, not a pattern over the target's spelling.

    ``resolved_roots`` reuses a root list already returned by
    :func:`_resolved_roots` so callers that also invoke :func:`classify_scope`
    do not resolve every registration twice (#4228).

    Raises:
        TargetTierUnknown: A registered root cannot be resolved; an alike-spelled
            root cannot be proven the same directory or a different one; two
            tiers are proven at one directory; or the root that owns ``path``
            is itself spelled as a tier only once folded, so its tier is unclear.
    """
    raw_roots = _resolved_roots(project_memory_dirs) if resolved_roots is None else resolved_roots
    roots = [(root, _folded(root)) for root in raw_roots]
    for ancestor in (path, *path.parents):
        folded = _folded(ancestor)
        # A list, not a set: Windows ``Path`` equality folds case, and two
        # registrations spelled apart must both be asked.
        owners: list[Path] = []
        for root, root_folded in roots:
            if ancestor.parts == root.parts:
                owners.append(root)
            elif folded == root_folded:
                same = _same_directory(ancestor, root)
                if same is None:
                    raise TargetTierUnknown(
                        "The target is spelled like a registered memory tier in another "
                        "case or Unicode form, and whether they are one directory could "
                        "not be told.",
                        "Spell the target as the tier is registered.",
                    )
                if same:
                    owners.append(root)
        tiers = {tier for tier in map(_registered_root_tier, owners) if tier is not None}
        if len(tiers) > 1:
            raise TargetTierUnknown(
                "Registered memory tiers of different kinds name the same directory."
            )
        if tiers:
            return tiers.pop()
    return None


def project_tier_user_base_error(base: Path, scope: str) -> str:
    """Standard error message for a user-tier base that is a project tier.

    Writers that *derive* their destination from ``memory_dirs[0]`` — the
    session-end summary archive, the Notion / Obsidian importers,
    ``mem_fetch``, scratch promote, ``mm review approve``,
    ``mm agent share``, ``mm shell``'s ``add`` — take no scope and no
    confirmation argument, because their destination is supposed to be
    the user tier. When the config makes it a project tier instead, the
    write is refused here (#2322).

    The rationale differs by tier and the message says which, because a
    reader who is told the wrong reason cannot act on it:

    * ``project_shared`` is git-tracked, so ADR-0011 §5 requires Gate B's
      explicit confirmation — which these surfaces have no way to take.
    * ``project_local`` is gitignored and has **no** Gate B. Nothing is
      being exposed; the refusal is that the write would be filed under
      a scope its caller never asked for, invisible to a default
      ``user``-scope read and to anyone else's checkout of the project.
    """
    if scope == "project_shared":
        why = (
            "Writes that derive their destination from the user-tier base would land "
            "in the git-tracked tier without the explicit confirmation ADR-0011 §5 "
            "requires, so they are refused."
        )
    else:
        why = (
            "Writes that derive their destination from the user-tier base would be "
            f"filed under scope='{scope}' — a tier their caller never asked for and "
            "a default user-scope read does not see — so they are refused."
        )
    return (
        f"indexing.memory_dirs[0] resolves to a registered {scope} tier: {base}. "
        f"{why}\n"
        "Put a user-tier directory first in indexing.memory_dirs, or remove the "
        "indexing.project_memory_dirs entry that registers it. (To write to the project "
        f"tier deliberately, use a surface that takes a scope, e.g. `mm add --scope={scope}`.)"
    )


def _user_base_tier_unknown_error(base: Path, cause: str) -> ConfigError:
    return ConfigError(
        f"indexing.memory_dirs[0] is spelled like a project memory tier: {base}. "
        f"{cause} Derived writes are refused until it is known.\n"
        "Put a user-tier directory first in indexing.memory_dirs, or repair the "
        "indexing.project_memory_dirs entry."
    )


def require_user_base(
    memory_dirs: Sequence[Path | str],
    project_memory_dirs: Sequence[Path | str],
    *,
    allow_project_tier: bool = False,
) -> Path:
    """Return the user-tier base directory (``memory_dirs[0]``), expanded and resolved.

    An empty ``indexing.memory_dirs`` is a valid "index nothing" state
    (#1768): read surfaces degrade gracefully, but any write that needs
    the user-tier base must refuse with an error that names the config
    field instead of crashing with ``IndexError``.

    The name is also a promise: the returned base must actually be the
    user tier. ``memory_dirs`` and ``project_memory_dirs`` can overlap —
    nothing in config validation forbids it — and every caller here
    writes without a Gate B confirmation, so a project-tier base is
    refused (#2322). ``project_memory_dirs`` is **required**, not
    defaulted: passing ``None`` to :func:`~memtomem.config.classify_scope`
    skips the registration check, and the *default* user directory
    ``~/.memtomem/memories`` matches the project path pattern at a
    positive offset. Registration is the only thing that separates the
    two, so the guard is worthless without the real list — and a
    defaulted parameter is an opt-out a future caller would take by
    accident.

    ``allow_project_tier`` is for the one shape that argument does not
    describe: a caller that has a Gate B of its own. The refusal exists
    because these surfaces cannot ask; a surface that *can* ask should
    ask, not be pre-empted. ``MemtomemStore.add`` is the case — it takes
    ``confirm_project_shared`` and gates the derived destination on it
    (#2321), so refusing here would remove a consented write the adapter
    deliberately supports. The flag is keyword-only and defaults to the
    refusal, so forgetting it errs toward *more* protection; a caller
    passing it is asserting it gates the destination itself, and the
    per-surface tests are what hold it to that.

    The classifier compares spellings, so another case or Unicode form of a
    registered tier — one directory on a filesystem that folds names and
    keeps the spelling through ``resolve()`` — classifies as ``user`` (#3981).
    A base that holds a tier marker once folded is therefore also asked which
    registered tier owns it by directory (:func:`project_tier_owning`). The
    registered roots are resolved once and shared between
    :func:`~memtomem.config.classify_scope` and :func:`project_tier_owning`
    (#4228). A base with no tier marker does not inspect the registry; a base
    spelled as a tier (in exact or folded form) does depend on it, and when
    ownership cannot be established — a registered root does not resolve, or
    the filesystem cannot tell whether two spellings are one directory — it
    is refused with :class:`~memtomem.errors.ConfigError` naming no registered
    path.

    Raises:
        ConfigError: When ``memory_dirs`` is empty, or — unless
            ``allow_project_tier`` — when its first entry is a
            registered project tier, in any spelling, or a base spelled as a
            tier whose tier cannot be established (including an unresolvable
            ``project_memory_dirs`` entry).
    """
    if not memory_dirs:
        raise ConfigError(EMPTY_MEMORY_DIRS_ERROR)
    base = Path(memory_dirs[0]).expanduser().resolve()
    if allow_project_tier:
        return base
    if _has_folded_tier_marker(base):
        try:
            roots = _resolved_roots(project_memory_dirs)
            scope, _ = classify_scope(base, resolved_roots=frozenset(roots))
            if scope == "user":
                scope = (
                    project_tier_owning(base, project_memory_dirs, resolved_roots=roots) or "user"
                )
        except TargetTierUnknown as exc:
            raise _user_base_tier_unknown_error(base, exc.cause) from None
    else:
        try:
            scope, _ = classify_scope(base, project_memory_dirs)
        except (OSError, RuntimeError, ValueError):
            raise _user_base_tier_unknown_error(base, _UNRESOLVABLE_REGISTRY_CAUSE) from None
    if scope != "user":
        raise ConfigError(project_tier_user_base_error(base, scope))
    return base


def resolve_memory_scope_dir(
    scope: TargetScope,
    project_root: Path | None,
    user_base: Path = DEFAULT_USER_MEMORY_DIR,
) -> Path:
    """Resolve an ADR-0011 memory scope to its canonical directory.

    Args:
        scope: One of ``user`` / ``project_shared`` / ``project_local``.
        project_root: Required when ``scope`` is a project tier; the
            project root (the grandparent of the
            ``.memtomem/memories[.local]`` entry registered in
            ``IndexingConfig.project_memory_dirs``). Pass ``None`` for
            ``user`` scope.
        user_base: Override for the user-tier base directory. Defaults
            to ``~/.memtomem/memories`` — the historical hardcoded path
            that ``mm add`` used pre-ADR-0011.

    Returns:
        The resolved, expanded canonical directory ``Path`` for the
        given scope. The directory may not exist yet; callers create it
        before writing.

    Raises:
        MemoryScopeError: When ``scope`` is a project tier but
            ``project_root`` is ``None``, or when ``scope`` is unknown.
    """
    if scope == "user":
        return user_base.expanduser().resolve()
    if project_root is None:
        raise MemoryScopeError(
            f"scope='{scope}' requires a registered project context "
            "(no project_memory_dirs entry covers the current cwd)."
        )
    if scope == "project_shared":
        return (project_root / ".memtomem" / "memories").resolve()
    if scope == "project_local":
        return (project_root / ".memtomem" / "memories.local").resolve()
    raise MemoryScopeError(f"unsupported memory scope: {scope!r}")


def resolve_project_tier_write_dir(
    scope: TargetScope,
    project_root: Path | None,
    user_base: Path = DEFAULT_USER_MEMORY_DIR,
) -> Path:
    """:func:`resolve_memory_scope_dir` for a write into the tier it returns.

    A project tier is derived from ``project_root`` and then resolved, so a
    tier directory, or the ``.memtomem`` holding it, delivered as a link names
    whatever the link points at — another project's registered tier among
    them, where the registration check finds it and the write lands (#3623).
    Such a tier is refused here with the indexer's own predicate,
    :func:`project_tier_is_relinked`, which the indexer uses to leave that
    tier out. It is judged before anything is resolved, so a link that loops
    is refused, not followed. The tier is then resolved by
    :func:`resolve_memory_scope_dir`; an ``OSError`` or ``RuntimeError`` from
    that resolution is refused the same way (#3646). One such failure is an
    entry swapped for a loop after the check, on a Python whose ``resolve()``
    raises on a loop (3.12 raises ``RuntimeError``, naming the absolute path). Where
    ``resolve()`` returns the spelled path instead (3.13+), that path is the
    answer. Only this resolution is covered: a tier resolved elsewhere, as
    the project-context lookup does, keeps its own behaviour, and an entry
    swapped after this returns is not bound to the later ``open``. Every
    other case is :func:`resolve_memory_scope_dir`'s answer, errors included.

    Raises:
        MemoryScopeError: As :func:`resolve_memory_scope_dir` does, and when
            the project tier is reached through a link, cannot be inspected,
            or fails to resolve. The message names only the entries relative
            to the project root: a web response carries it.
    """
    if project_root is not None and scope in ("project_shared", "project_local"):
        if project_tier_is_relinked(project_tier_dir(scope, project_root)):
            raise MemoryScopeError(_relinked_tier_refusal(scope))
        try:
            return resolve_memory_scope_dir(scope, project_root, user_base)
        except (OSError, RuntimeError):
            # The exception names the absolute path; the refusal must not.
            raise MemoryScopeError(_relinked_tier_refusal(scope)) from None
    return resolve_memory_scope_dir(scope, project_root, user_base)


def _relinked_tier_refusal(scope: str) -> str:
    """The write resolver's refusal of a project tier, naming only project-relative entries."""
    entry = f".memtomem/{_PROJECT_TIER_DIR_NAMES[scope]}"
    return (
        f"{entry}, or the .memtomem directory holding it, is a symbolic link or "
        "junction, or could not be inspected; nothing was written. Replace a link "
        "with a regular directory, or make the entry readable."
    )


def resolve_scope_target(
    base: Path,
    name: str | Path,
    *,
    scope: str | None,
    project_memory_dirs: Sequence[Path | str],
) -> Path:
    """Return ``base / name`` resolved, refusing a link that carries it elsewhere.

    For a target a writer derives rather than one its caller names: the day
    file, a summary's own file. The gates were run for the scope that chose
    ``base``, so the write is judged where it resolves (#2807): a link at the
    target, or at a component of ``name``, must not carry it out of ``base``
    or into a tier nested inside it. ``scope=None`` checks containment only,
    for a caller that classifies the resolved target and gates that tier
    itself.

    With a ``scope``, the resolved target must also be owned by that tier's
    directory (:func:`project_tier_owning`), not only be spelled like it: a link
    can lead into a shared tier registered inside a local one, or to another
    spelling of a registered tier (#3268). For a project scope that is always
    asked. For ``user`` it is asked only when resolving changed the path, so an
    ordinary day file does not depend on every registered root resolving.

    The check is made when the target is chosen. The writer's read is bound to
    the returned path (``memory_writer.read_for_append``, #2819), and its
    append and re-index to the file that read found, so a link put on the path
    after this check refuses the write. Not seen: a link present only while
    the gates run and gone before the read, since the gates look the path up
    on their own; and what ``read_for_append`` and the writer state they do
    not bind (a platform that cannot name an open file, a new file on Windows,
    a filesystem with no inode numbers).

    Raises:
        MemoryScopeError: When the resolved target is outside ``base``,
            classifies to a scope other than ``scope``, or is owned by another
            tier or by a tier that cannot be established.
    """
    resolved_base = base.resolve()
    target = (base / name).resolve()
    if target.is_relative_to(resolved_base) and (
        scope is None
        or (
            _classified_as(target, scope, project_memory_dirs)
            and _owned_as(target, scope, resolved_base / name, project_memory_dirs)
        )
    ):
        return target
    where = "the memory directory" if scope is None else f"the {scope} memory directory"
    raise MemoryScopeError(
        f"{base / name} resolves to {target}, which is not in {where} {base}; nothing "
        "was written. Remove the link on that path, or replace it with a regular file "
        "or directory."
    )


def _classified_as(target: Path, scope: str, project_memory_dirs: Sequence[Path | str]) -> bool:
    """Whether ``classify_scope`` reads ``target`` as ``scope``, refusing without a path.

    A project-shaped target makes the classifier resolve every registered root,
    and the error an unresolvable one raises names it.
    """
    try:
        return classify_scope(target, project_memory_dirs)[0] == scope
    except (OSError, RuntimeError, ValueError):
        raise MemoryScopeError(
            "An indexing.project_memory_dirs entry could not be resolved, so which memory "
            "tier the target is in is unknown. Nothing was written."
        ) from None


def _owned_as(
    target: Path, scope: str, spelled: Path, project_memory_dirs: Sequence[Path | str]
) -> bool:
    """Whether the tier that owns ``target`` by directory is ``scope``.

    ``user`` is not asked when ``target`` is ``spelled`` component for
    component: no link was followed, so the target is where its caller chose.
    """
    if scope == "user" and target.parts == spelled.parts:
        return True
    try:
        owner = project_tier_owning(target, project_memory_dirs)
    except TargetTierUnknown as exc:
        raise MemoryScopeError(f"{exc} Nothing was written.") from None
    return (owner or "user") == scope


def explicit_target_tier_refusal(
    target: Path,
    scope: str,
    *,
    memory_dirs: Sequence[Path | str],
    project_memory_dirs: Sequence[Path | str],
    scope_hint: Callable[[str], str],
) -> str | None:
    """Why a caller-named append target may not be written for ``scope``, or ``None``.

    The CLI and web confine an explicit file to the directory ``scope`` chose,
    but a tier registered inside that directory is another tier with its own
    gates (#2821). The target is judged by the tier it is in: which configured
    directory owns it, and which tier the indexer will label its rows with
    (:func:`~memtomem.integrations.langgraph.resolve_target_scope`, the gate
    ADR-0042 published so that it is not copied). Any other tier is refused,
    with or without that tier's confirmation, as the day file is (#2807).

    ``scope_hint`` renders, in the caller's vocabulary, how to write with a
    tier's own scope.
    """
    from memtomem.integrations.langgraph import (
        TierWouldNotRoundTrip,
        UnregisteredProjectTarget,
        resolve_target_scope,
    )

    try:
        tier = resolve_target_scope(target, list(memory_dirs), list(project_memory_dirs))
    except (TierWouldNotRoundTrip, UnregisteredProjectTarget) as exc:
        return f"{exc} Nothing was written."
    except TargetTierUnknown as exc:
        return f"Could not tell which memory tier {target} is in ({exc}); nothing was written."
    if tier == scope:
        return None
    return (
        f"{target} is in the {tier} memory tier, not the {scope} one; nothing was written. "
        f"Choose a file outside that tier, or write to it from its project with "
        f"{scope_hint(tier)}."
    )


_FS_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]")

# Digest length and readable-slug budget for per-namespace day files. 16 hex
# chars is far below birthday risk for the number of namespaces one store
# holds, and the slug cap keeps the whole component well inside the 255-byte
# limit every supported filesystem enforces.
_NS_DIGEST_LEN = 16
_NS_SLUG_MAX_BYTES = 60

# Bounded re-target attempts when the in-lock namespace disagrees with the
# pre-lock one the day file's name was built from (issue #2005). Each attempt
# costs one lock acquisition and nothing durable, but an unbounded loop would
# spin forever against a session that keeps flipping.
NS_RETARGET_ATTEMPTS = 3

NS_RETARGET_EXHAUSTED_ERROR = (
    "the active session's namespace kept changing while acquiring the write "
    "lock; nothing was written. Retry, or pass an explicit namespace to pin "
    "the target."
)


def day_file_name(namespace: str | None, default_namespace: str, *, date_str: str) -> str:
    """Return the default append target's file name for ``namespace`` (issue #2005).

    ``index_file`` applies a namespace to *every* chunk of the file it
    re-chunks, so two entries with different namespaces sharing one file
    lose the earlier namespace as soon as chunk merging joins them. A day
    file is the one target every write of the day shares, so the fix is to
    give each namespace its own day file: merging cannot cross files.

    The default namespace keeps the historical ``{date}.md`` name — both
    ``None`` (the engine's "untagged" carve-out, see
    ``IndexingEngine._resolve_namespace``) and an explicit value equal to
    ``default_namespace`` map to it, because both resolve to the same
    stored namespace.

    Every non-default namespace gets a digest of its exact bytes appended,
    and the readable part is only a hint. Nothing weaker is safe, because
    the whole guarantee is "one file, one namespace":

    - The readable part is lossy. Namespaces may contain characters that
      are illegal in file names (``agent-runtime:planner`` is the common
      case; ``:`` is invalid on Windows), so anything outside
      ``[A-Za-z0-9._-]`` becomes ``-``. Without the digest, ``a:b`` and a
      literal namespace ``a-b`` would share a file.
    - The readable part is not case-distinguishing on the default macOS
      and Windows filesystems, where ``Foo`` and ``foo`` name the same
      file. The digest is over the exact string, so case-only differences
      still land in different files.
    - Filename components are capped (255 bytes almost everywhere), so the
      readable part is truncated on a UTF-8 boundary. Truncation is
      another way two namespaces collide, which the digest again settles.
    """
    if namespace is None or namespace == default_namespace:
        return f"{date_str}.md"
    digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:_NS_DIGEST_LEN]
    slug = _FS_UNSAFE_RE.sub("-", namespace).strip("-")
    slug = slug.encode("utf-8")[:_NS_SLUG_MAX_BYTES].decode("utf-8", "ignore").strip("-")
    return f"{date_str}--{slug}-{digest}.md" if slug else f"{date_str}--{digest}.md"


#: A non-default day file's name, as :func:`day_file_name` writes it with a slug.
#: The digest-only form (``{date}--{digest}.md``) is deliberately not matched:
#: with no slug there is no candidate to check the digest against.
_DAY_FILE_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})--(?P<slug>.+)-(?P<digest>[0-9a-f]{%d})\.md" % _NS_DIGEST_LEN
)

#: How many hex digits of a random token :func:`share_copy_file_name` appends.
_SHARE_TOKEN_LEN = 12

#: A share copy's name: a day file's stem, ``-``, the token. A day file's own name
#: never matches, because the 13th character before its ``.md`` is a digit of its
#: 16-digit digest, not a ``-``. Other names can match (a consolidation summary's
#: ends in a 12-digit token too), and declare nothing: a name declares only what
#: remains without the token, so only when that is a day file's name.
_SHARE_COPY_RE = re.compile(r"(?P<day>.+)-[0-9a-f]{%d}\.md" % _SHARE_TOKEN_LEN)

#: How many candidates :func:`decode_day_file_namespace` tries before giving up
#: (ADR-0043 §1). 2^16 is about 0.1 s of hashing, once per namespace per run.
_DECODE_BUDGET = 1 << 16

#: What ``day_file_name`` can have trimmed from the slug's ends: a ``-`` it
#: wrote itself, or the ``:`` (or any other unsafe character) it turned into
#: one. Two at the end, one at the start: the handoff workflow trims only
#: leading ``-`` from its project slug, so ``shared:repo-copy-`` is a real shape.
_EDGE_CHARS = ("-", ":")
_LEADS = ("", *_EDGE_CHARS)
_TRAILS = ("", *_EDGE_CHARS, *(a + b for a in _EDGE_CHARS for b in _EDGE_CHARS))


def decode_day_file_namespace(name: str) -> str | None:
    """The namespace a day file's *name* declares, or ``None`` (ADR-0043).

    ``day_file_name`` writes ``{date}--{slug}-{sha256(ns)[:16]}.md``, where the
    slug is the namespace with every character outside ``[A-Za-z0-9._-]``
    turned into ``-`` and the ends trimmed. For the namespaces memtomem
    produces, the only such character is the ``:`` between segments, so the
    slug is the candidate: turn some of its ``-`` back into ``:`` (fewest
    first), put back a trimmed edge, and keep the candidate whose digest
    matches.

    A match is accepted only if ``day_file_name`` writes exactly this name
    for it again and the write gate accepts it. The re-encoding check is what
    makes truncation safe without special-casing it: a truncated slug's
    candidates are all shorter than the namespace, so none of them reproduces
    the digest.

    The digest is a 64-bit truncation, so this is recovery, not proof: a file
    named like a day file declares its namespace whoever wrote it.
    """
    m = _DAY_FILE_RE.fullmatch(name)
    if m is None:
        return None
    candidate = _decode_slug(m["slug"], m["digest"])
    if candidate is None:
        return None
    # ``day_file_name`` only maps ``default_namespace`` to the bare form, so any
    # value the gate refuses as a namespace stands in for "never the default".
    if day_file_name(candidate, "", date_str=m["date"]) != name:
        return None
    try:
        validate_writable_namespace(candidate)
    except InvalidNameError:
        return None
    return candidate


def day_file_declaration(path: Path) -> tuple[str | None, bool]:
    """The namespace the file ``path`` resolves to declares by name, and whether it is
    named like a day file at all.

    ``(None, True)`` is a day-file-shaped name that did not decode — what the
    indexer counts so an unrecovered rebuild is visible. Resolved because the
    indexer decides on the resolved path (``_index_file``'s ``decision_path``)
    while discovery keeps symlink names: decoding the link's name would preview
    one namespace and index another.

    A share copy's name (:func:`share_copy_file_name`) declares what the day
    file it was named after would: its token is dropped and the rest decoded.
    """
    try:
        name = resolve_path(path).name
    except OSError:
        name = path.name
    copy = _SHARE_COPY_RE.fullmatch(name)
    if copy is not None:
        name = copy["day"] + ".md"
    return decode_day_file_namespace(name), _DAY_FILE_RE.fullmatch(name) is not None


@functools.lru_cache(maxsize=1024)
def _decode_slug(slug: str, digest: str) -> str | None:
    dashes = [i for i, ch in enumerate(slug) if ch == "-"]
    tried = 0
    for turns in range(len(dashes) + 1):
        for positions in itertools.combinations(dashes, turns):
            chars = list(slug)
            for pos in positions:
                chars[pos] = ":"
            core = "".join(chars)
            for lead in _LEADS:
                for trail in _TRAILS:
                    tried += 1
                    if tried > _DECODE_BUDGET:
                        return None
                    candidate = lead + core + trail
                    if (
                        hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:_NS_DIGEST_LEN]
                        == digest
                    ):
                        return candidate
    return None


#: Directory, under a scope's memory base, that holds agent consolidation summaries.
CONSOLIDATION_DIR = "consolidated"


def consolidation_file_name(source_name: str, run_id: int, *, date_str: str) -> str:
    """Return the file, relative to a scope base, for one agent consolidation summary.

    Each summary gets a file of its own (#2802): in the shared day file a
    summary can be re-chunked together with a neighbouring entry, and its new
    chunk id drops the ``consolidated_into`` edges that mark its originals as
    covered. The source name is only a readable hint, slugged like a day
    file's namespace. The run id names the ``maintenance_runs`` row, and the
    random token keeps the name fresh when a reset store reuses run ids. The
    writer refuses a file that already exists rather than append a second
    entry to it (``_mem_add_core``'s ``new_file_only``, #3474). The name never
    ends in ``.consolidated.md``, the policy's virtual summary suffix.
    """
    stem = Path(source_name).stem
    slug = _FS_UNSAFE_RE.sub("-", stem).strip("-")
    slug = slug.encode("utf-8")[:_NS_SLUG_MAX_BYTES].decode("utf-8", "ignore").strip("-")
    token = uuid.uuid4().hex[:12]
    name = (
        f"{date_str}-{slug}-run{run_id}-{token}.md"
        if slug
        else f"{date_str}-run{run_id}-{token}.md"
    )
    return f"{CONSOLIDATION_DIR}/{name}"


#: The basename :func:`consolidation_file_name` writes. The directory is not part
#: of it: ``memory-migrate`` moves a file to ``<to_dir>/<same name>``.
_CONSOLIDATION_FILE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}-(?:[A-Za-z0-9._-]+-)?run\d+-[0-9a-f]{12}\.md"
)


#: Directory, under a scope's memory base, that holds ``mem_agent_share`` copies.
SHARE_COPY_DIR = "shared-copies"


def share_copy_file_name(namespace: str | None, default_namespace: str, *, date_str: str) -> str:
    """Return the file, relative to a scope base, for one share copy (#3324).

    Each copy gets a file of its own, as a consolidation summary does (#2802).
    In the namespace's day file a short copy is merged into the chunk of the
    entry before it, and when that entry is an earlier copy its ``chunk_links``
    row makes the re-index refuse to drop the old chunk id: the copy lands on
    disk unindexed, and the whole file stops indexing. A file of its own holds
    one entry, so nothing else is ever merged into or overlapped with it.

    The name is the day file's name with a random token before ``.md``, so a
    rebuild restores its namespace the way it restores a day file's
    (:func:`day_file_declaration`), and moving it keeps it from ever becoming a
    day file that later writes would append to. The writer refuses an existing
    file rather than append to it (``_mem_add_core``'s ``new_file_only``).
    """
    day = day_file_name(namespace, default_namespace, date_str=date_str)
    token = uuid.uuid4().hex[:_SHARE_TOKEN_LEN]
    return f"{SHARE_COPY_DIR}/{day.removesuffix('.md')}-{token}.md"


#: The file a repository commits to keep one file per ``project_shared`` write
#: (ADR-0051), beside the tier directory in ``.memtomem``.
SHARED_MEMORY_MARKER = "shared-memory.json"
ENTRY_FILES_LAYOUT = "entry-files"
_ENTRY_FILES_VERSION = 1
_MARKER_MAX_BYTES = 4096

#: What :func:`default_write_file_name` writes for an opted-in repository, below its
#: ``{date}/`` directory: a day file's stem, ``-``, the token.
_ENTRY_FILE_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})(?P<namespace>--(?:.+-)?[0-9a-f]{%d})?"
    r"-(?P<token>[0-9a-f]{%d})\.md" % (_NS_DIGEST_LEN, _SHARE_TOKEN_LEN)
)


def shared_memory_marker_path(project_root: Path) -> Path:
    """Where ``project_root``'s ADR-0051 marker is, whether or not it exists."""
    return project_root / ".memtomem" / SHARED_MEMORY_MARKER


def _marker_refusal(reason: str) -> MemoryScopeError:
    # Names the file by its project-relative path and never quotes it: the
    # checkout wrote it, and a web response carries this text.
    return MemoryScopeError(
        f".memtomem/{SHARED_MEMORY_MARKER} {reason}, so how this repository stores shared "
        "memory is unknown; nothing was written. project_shared writes are refused until it is "
        'fixed. A valid file holds {"layout": "entry-files", "version": 1}.'
    )


def project_uses_entry_files(project_root: Path) -> bool:
    """Whether ``project_root`` committed the marker that asks for entry files (ADR-0051).

    ``False`` only when there is no marker. One that cannot be read, or that
    names a layout or version this code does not know, raises: the day file it
    would otherwise fall back to is where merge conflicts come from, and
    nothing would say that they are back.

    Raises:
        MemoryScopeError: The marker is there and does not say ``entry-files``,
            version 1.
    """
    marker = shared_memory_marker_path(project_root)
    try:
        if not stat_mod.S_ISREG(marker.lstat().st_mode):
            raise _marker_refusal("is not a regular file")
        # ``O_NONBLOCK``: a FIFO put there since must not hold the write.
        with open(
            marker,
            "rb",
            opener=lambda path, flags: os.open(path, flags | getattr(os, "O_NONBLOCK", 0)),
        ) as f:
            data = f.read(_MARKER_MAX_BYTES + 1)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        raise _marker_refusal("could not be read") from None
    if len(data) > _MARKER_MAX_BYTES:
        raise _marker_refusal("is too large")
    try:
        # ``RecursionError``: deeply nested arrays, from a file the checkout wrote.
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _marker_refusal("is not valid JSON") from None
    if not isinstance(value, dict):
        raise _marker_refusal("is not a JSON object")
    version = value.get("version")
    if value.get("layout") != ENTRY_FILES_LAYOUT or (type(version), version) != (
        int,
        _ENTRY_FILES_VERSION,
    ):
        raise _marker_refusal("names a layout or version this memtomem does not support")
    return True


def uses_entry_files(path: Path, scope: str) -> bool:
    """Whether a ``scope`` write at or below ``path`` follows ADR-0051.

    ``path`` is a tier directory, or a file in one; its own innermost
    ``.memtomem/memories`` pair names the project whose marker is read, which
    for a linked worktree is the registered checkout (ADR-0050). Only
    ``project_shared`` can opt in, so no other scope looks for a marker: the
    user tier's default directory is spelled like a project tier of ``$HOME``.

    Raises:
        MemoryScopeError: As :func:`project_uses_entry_files`.
    """
    if scope != "project_shared":
        return False
    found = _innermost_project_marker(path)
    if found is None or found[0] != "project_shared":
        return False
    return project_uses_entry_files(found[1])


def new_entry_token() -> str:
    """The random part of an entry file's name (ADR-0051).

    Drawn once per operation, before the target is resolved: the target is
    named again inside the lock when the session's namespace changed (#2005),
    and a token drawn there would never give the same name twice.
    """
    return uuid.uuid4().hex[:_SHARE_TOKEN_LEN]


def default_write_file_name(
    namespace: str | None, default_namespace: str, *, date_str: str, token: str | None
) -> str:
    """The file, relative to a tier directory, for a write that names none.

    Without a ``token`` it is the namespace's day file (:func:`day_file_name`).
    With one it is an entry file, ``{date}/{day-file stem}-{token}.md``, which no
    other write shares (ADR-0051). ``shared_entry.WriteLayout`` decides which, and
    every surface that can write to ``project_shared`` takes its target from there.
    The name has the shape of a share copy's, so :func:`day_file_declaration` reads
    its namespace back in a rebuild.
    """
    day = day_file_name(namespace, default_namespace, date_str=date_str)
    return day if token is None else f"{date_str}/{day.removesuffix('.md')}-{token}.md"


class EntryFileName(NamedTuple):
    """The parts of an entry file's name (ADR-0051)."""

    date: str
    #: ``--{slug}-{digest}`` or ``--{digest}``, and ``""`` for the default namespace.
    namespace_part: str
    token: str

    def successor(self, *, date_str: str, token: str) -> str:
        """The tier-relative name of the file that replaces this one: same namespace part."""
        return f"{date_str}/{date_str}{self.namespace_part}-{token}.md"


def parse_entry_file(path: Path) -> EntryFileName | None:
    """The parts of ``path``'s name, or ``None`` when it is not an entry file's.

    The one answer to that question, for the index, the writers, setup and what
    they report. It is the name :func:`default_write_file_name` writes, at the
    place it writes it: ``.memtomem/memories/{date}/``. A share copy, a file moved
    out of its directory and one deeper in the tier are not entry files.
    """
    m = _ENTRY_FILE_RE.fullmatch(path.name)
    if m is None or path.parts[-4:-1] != (".memtomem", "memories", m["date"]):
        return None
    return EntryFileName(m["date"], m["namespace"] or "", m["token"])


def resolve_entry_target(
    base: Path, name: str, *, project_memory_dirs: Sequence[Path | str]
) -> Path:
    """:func:`resolve_scope_target` for an entry file, refusing any link on ``name``.

    The directory is part of what makes a file an entry file. A ``{date}`` linked to
    another directory of the tier stays inside it, but later edits and the index
    would see an ordinary file there.

    Raises:
        MemoryScopeError: As :func:`resolve_scope_target`, or ``name`` leads elsewhere.
    """
    target = resolve_scope_target(
        base, name, scope="project_shared", project_memory_dirs=project_memory_dirs
    )
    if target.parts != (base.resolve() / name).parts:
        raise MemoryScopeError(
            f"{base / name} resolves to {target}; nothing was written. Replace the link on that "
            "path with a regular directory."
        )
    return target


def is_entry_file(path: Path) -> bool:
    """Whether ``path`` is named like an entry file."""
    return parse_entry_file(path) is not None


#: The one line a replaced or deleted entry file holds (ADR-0051 §2). Not 0 bytes:
#: when a branch that was squash-merged is merged again, git has no common version
#: of the file and takes the side with text over an empty one, which brought the
#: memory back. With this line the union merge rule keeps both, and the line wins.
RETIRED_ENTRY_LINE = "<!-- memtomem: replaced -->"

NO_TEXT_REFUSAL = (
    "The entry is only a heading or a header, so no search would find it; nothing was written. "
    "Add a line of text and retry."
)

RETIRED_LINE_REFUSAL = (
    f"The text holds the line `{RETIRED_ENTRY_LINE}`, which marks a replaced or deleted shared "
    "memory, so the entry would never be found; nothing was written. Change that line and retry."
)


def holds_retired_line(text: str) -> bool:
    """Whether :data:`RETIRED_ENTRY_LINE` is a whole line of ``text``, newlines as the indexer reads them."""
    return f"\n{RETIRED_ENTRY_LINE}\n" in f"\n{text}\n"


def retired_entry_text(text: str) -> str:
    """What a retired entry file holds beside :data:`RETIRED_ENTRY_LINE`, ``""`` for nothing.

    Text here is either the old one, which a merge kept after a squash merge, or
    a change somebody on a version without this layout made to the file at the
    same time. Which of the two it is cannot be told from the file.
    """
    return "\n".join(row for row in text.split("\n") if row != RETIRED_ENTRY_LINE).strip()


def retired_text_note(count: int) -> str:
    """What an index pass says about ``count`` files with :func:`retired_entry_text`."""
    files = "1 replaced shared memory" if count == 1 else f"{count} replaced shared memories"
    return (
        f"Still holds text: {files}. It is not indexed. It can be a change that somebody on an "
        "older memtomem made at the same time; `mm mem init --scope project_shared` lists the files."
    )


def keeps_entry_file(path: Path, scope: str) -> bool:
    """Whether ``path`` is an entry file of a tier that opted in, as the index reads it.

    A marker that cannot be read counts as one: losing it must not bring retired
    text back.
    """
    if scope != "project_shared" or not is_entry_file(path):
        return False
    try:
        return uses_entry_files(path, scope)
    except MemoryScopeError:
        return True


def is_retired_entry(path: Path, scope: str, text: str) -> bool:
    """Whether ``text``, read from ``path``, is a replaced or deleted entry file.

    Wherever the line is: a union merge can leave the old text above or below
    it. Only in a file :func:`keeps_entry_file` names; anywhere else the line is
    ordinary text.
    """
    return holds_retired_line(text) and keeps_entry_file(path, scope)


def entry_file_exists_refusal(target: Path) -> str:
    """The refusal for a write whose own new file is already there."""
    return f"{target} already exists; nothing was written. Retry to write to a new file."


def is_consolidation_summary_file(path: Path) -> bool:
    """Whether *path* is named like a file :func:`consolidation_file_name` wrote."""
    return _CONSOLIDATION_FILE_RE.fullmatch(path.name) is not None


def namespace_mix_error(
    target: Path,
    existing: Iterable[str],
    resolved: str,
    *,
    override_hint: str,
) -> str | None:
    """Refusal message when a write would mix namespaces in one file (issue #2005).

    Returns ``None`` when the write is safe: the file holds no chunks yet,
    or every stored namespace already equals ``resolved``. Otherwise the
    append would let re-chunking merge this entry with the existing ones
    and silently restamp *their* namespace to ``resolved``.

    ``resolved`` must be the namespace ``index_file`` will actually apply
    — callers map the engine's ``None`` carve-out through
    ``memtomem.models.stored_namespace`` first, so the comparison is
    against what is stored rather than what was passed in.

    ``override_hint`` is the surface's own spelling of the escape hatch
    (``--allow-namespace-mix`` for the CLI, ``allow_namespace_mix=true``
    for MCP/web) so the remediation names a command the reader can run.
    """
    others = sorted({ns for ns in existing if ns != resolved})
    if not others:
        return None
    listed = ", ".join(f"'{ns}'" for ns in others)
    return (
        f"{target} already holds namespace(s) {listed}; this write resolves to "
        f"namespace '{resolved}'. Appending would re-chunk the file and can "
        f"silently move the existing '{others[0]}' content into '{resolved}' "
        "(issue #2005).\n"
        f"Either write under the namespace the file already uses, omit the "
        "explicit file so the write lands in that namespace's own day file, or "
        f"pass {override_hint} to mix namespaces anyway."
    )


def namespace_name_mix_error(
    target: Path, declared: str, resolved: str, *, override_hint: str
) -> str:
    """Refusal message when a write's namespace differs from the one ``target``'s
    name declares (ADR-0043 §3)."""
    return (
        f"{target.name} is named as the day file of namespace '{declared}'; this write "
        f"resolves to namespace '{resolved}'. A rebuilt index restores a day file's "
        f"namespace from its name, so this entry would move to '{declared}' then.\n"
        "Either write under that namespace, omit the explicit file so the write lands "
        f"in its own namespace's day file, or pass {override_hint} to write anyway."
    )


async def namespace_for_mixed_append(
    *, index_engine: Any, target: Path, effective_ns: str | None
) -> str | None:
    """The namespace to index an append with when the caller overrides the mix guard.

    A file stored under two Unicode spellings is rebuilt as a whole, and the
    indexer refuses that without a named namespace when its rows span several.
    The override accepts the mix, so name the one the write resolves to before
    the append: a refusal afterwards leaves the entry in the file, not indexed.
    The indexer does not refuse any other file, so those keep ``effective_ns``.
    A failed lookup keeps it too: the guard offers the override for that case.
    """
    from memtomem.indexing.engine import IndexEngine

    if effective_ns is not None or not isinstance(index_engine, IndexEngine):
        return effective_ns
    try:
        decision = await index_engine.namespace_decision_for(target)
    except Exception:
        logger.warning("could not resolve the namespace of %s", target, exc_info=True)
        return None
    if decision.reason != "mixed_force_refused":
        return None
    return stored_namespace(decision.target)


async def namespace_mix_refusal(
    *,
    index_engine: Any,
    storage: Any,
    target: Path,
    effective_ns: str | None,
    override_hint: str,
) -> str | None:
    """Surface-neutral wrapper around :func:`namespace_mix_error` (issue #2005).

    Preview the stored namespaces without pinning the requested namespace.
    An explicit namespace answers where the write will land, but it bypasses
    the stored lookup. The unpinned decision also sees any legacy keys the
    indexer will rebuild when it appends.

    From there it decides from the file's name, the file, and the stored rows:

    - A name that declares a namespace (ADR-0043): refuse a write that
      resolves to another one, whatever the file holds. A rebuild would move
      the entry to the declared namespace.
    - Missing or empty file: nothing to protect. Any rows are stale (a
      deleted file whose chunks have not been reaped), so they are
      ignored rather than refusing a write against content that no
      longer exists.
    - Content and rows: compare, and refuse on disagreement.
    - Content but no rows: allowed. Unindexed text has no stored
      namespace to lose, so indexing it alongside this write assigns one
      for the first time rather than moving it — a weaker event than the
      one this guard exists to stop. Refusing here would also break the
      idempotency contract, since "appended, then indexing failed" is
      exactly this state and its keyed retry must report the pending
      claim rather than a namespace error.

    A namespace query that *fails* refuses, and so does a ``stat`` that
    fails for any reason other than "the file is not there". In both cases
    the guard cannot tell a safe write from an unsafe one, and the failure
    mode it protects against is silent data movement — for which "proceed
    and hope" is the wrong default. The override releases the write either
    way.
    """
    # ``stat`` directly rather than ``is_file() and stat()``: only "it isn't
    # there" means there is nothing to protect, and ``Path.is_file`` decides
    # which errors count as "isn't there" with its own list —
    # ``pathlib._ignore_error`` swallows ENOENT, ENOTDIR, EBADF *and ELOOP*
    # alike, returning False for all four. A symlink loop is not absence: the
    # file may well hold another namespace's entries and we cannot see them,
    # yet routing through ``is_file`` would report "no content" and let the
    # append restamp exactly what this guard exists to protect. Branching on
    # the exception type here keeps that call ours rather than pathlib's.
    try:
        st = target.stat()
    except (FileNotFoundError, NotADirectoryError):
        # ENOENT / ENOTDIR: the target cannot exist, so there is nothing to
        # protect and a brand-new day file must not be refused.
        has_content = False
    except OSError as exc:
        # Everything else — a permission error, a dead mount, a symlink loop —
        # hides a file that may exist, so it takes the same fail-closed path
        # as an unanswerable store query.
        logger.warning("namespace mix guard could not stat %s", target, exc_info=True)
        return (
            f"could not read {target} to check which namespace it holds "
            f"({exc.__class__.__name__}). Appending could silently move its "
            f"existing entries into another namespace (issue #2005). Retry, "
            f"or pass {override_hint} to append anyway."
        )
    else:
        has_content = stat_mod.S_ISREG(st.st_mode) and st.st_size > 0
    declared, _shaped = day_file_declaration(target)
    if declared is not None and (effective_ns is None or effective_ns != declared):
        # ADR-0043 §3: a file named like a day file declares its namespace,
        # empty or not, rows or not. A write under another namespace would be
        # indexed under it now and under the declared one after a rebuild, so
        # it is refused like any other mix. A write that names the declared
        # namespace — every default-target ``mem_add`` — skips the resolution.
        try:
            resolved_now = await index_engine.effective_namespace_for(target, effective_ns)
        except Exception:
            logger.warning("namespace mix guard could not resolve %s", target, exc_info=True)
            return (
                f"could not determine which namespace a write to {target} resolves to "
                "(the chunk store did not answer). Retry, or pass "
                f"{override_hint} to append anyway."
            )
        if stored_namespace(resolved_now) != declared:
            return namespace_name_mix_error(
                target, declared, stored_namespace(resolved_now), override_hint=override_hint
            )
    if not has_content:
        # A brand-new day file is the common case, and it needs neither a
        # namespace resolution nor a query.
        return None
    from memtomem.indexing.engine import IndexEngine

    try:
        if isinstance(index_engine, IndexEngine):
            decision = await index_engine.namespace_decision_for(target)
            resolved = effective_ns if effective_ns is not None else decision.target
            existing = decision.stored
        else:
            # Adapters exposing only the effective namespace need a separate lookup.
            resolved = await index_engine.effective_namespace_for(target, effective_ns)
            existing = await storage.namespaces_for_source(target)
    except Exception:
        logger.warning("namespace mix guard could not resolve %s", target, exc_info=True)
        return (
            f"could not determine which namespace {target} already holds "
            "(the chunk store did not answer). Appending could silently move "
            "its existing entries into another namespace (issue #2005). "
            f"Retry, or pass {override_hint} to append anyway."
        )
    stored = stored_namespace(resolved)
    return namespace_mix_error(target, existing, stored, override_hint=override_hint)


def project_tier_registration_error(target_dir: Path, scope: TargetScope) -> str:
    """Standard error message for an unregistered project-tier write.

    ADR-0011: project-tier writes are only safe when the target tier
    directory is present in ``IndexingConfig.project_memory_dirs``.
    Without registration the read/search boundary and the indexing
    watcher both miss the write — rows persist with
    ``scope='project_shared'`` / ``project_local'`` but stay invisible
    to default search/recall. The hint is centralised here so every
    write surface (MCP ``mem_add`` / ``mem_batch_add``, CLI
    ``mm add``, ``mm context memory-migrate``) emits the same
    setup instruction.
    """
    return (
        f"Target tier {target_dir} is not registered in "
        "IndexingConfig.project_memory_dirs. Writing without registration "
        "would persist a row with the requested scope but the read "
        "surface and indexing watcher would not see it.\n"
        f"Run `mm mem init --scope={scope}` in a terminal from the project "
        f'root, then retry with scope="{scope}". (Registration is CLI-only '
        "by design; alternatively edit ~/.memtomem/config.json and add "
        f"{target_dir} to indexing.project_memory_dirs.)"
    )


_PROJECT_TIER_DIR_NAMES = {"project_shared": "memories", "project_local": "memories.local"}


def project_tier_dir(scope: str, project_root: Path) -> Path:
    """A project tier's directory as spelled under ``project_root``, unresolved.

    :func:`resolve_memory_scope_dir` returns where that path leads. This is
    the path itself, for a caller that has to ask whether it is a link
    (:func:`project_tier_is_relinked`).
    """
    return project_root / ".memtomem" / _PROJECT_TIER_DIR_NAMES[scope]


def project_tier_is_relinked(tier_dir: Path) -> bool:
    """Whether a project tier directory, or the ``.memtomem`` holding it, is a link.

    Those two entries live in the project's checkout, and a checkout can
    deliver either one as a symbolic link. The directory then names whatever
    the link points at: ``memories -> ..`` makes the whole project the tier.
    Nothing above the project root is asked about; that part of the path is
    the machine's, not the repository's. Each entry is judged by
    :func:`entry_is_link`, so an entry that cannot be inspected counts as a
    link: a tier nobody can vouch for is not used, and the caller goes on to
    its other directories.
    """
    tier_dir = tier_dir.expanduser()
    return any(entry_is_link(entry) for entry in (tier_dir, tier_dir.parent))


def entry_is_link(entry: Path) -> bool:
    """Whether ``entry`` itself is a symbolic link or a junction.

    Only the last component is asked about; links above it are followed. A
    missing entry is not a link. An entry that cannot be inspected counts as
    one. ``lstat`` is asked directly because ``Path.is_symlink`` answers
    ``False`` for some errors and raises for others, and which ones has
    changed between Python versions.
    """
    try:
        mode = entry.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return stat_mod.S_ISLNK(mode) or entry.is_junction()


class ProjectEntryRelinked(ValueError):
    """A project path memtomem would write through, or copy from, is a link.

    ``entry`` is the linked entry, relative to the project root and spelled
    with forward slashes. The message names only that entry: the link's
    target can sit anywhere, and a web response must not carry it.
    """

    def __init__(self, entry: str) -> None:
        self.entry = entry
        super().__init__(
            f"{entry} is a symbolic link or junction inside the project; memtomem does not "
            "write through it or copy from it. Replace it with a regular directory or file "
            "to continue."
        )


def relinked_project_entry(project_root: Path, rel: Path, *, judge_leaf: bool) -> str | None:
    """The first entry of ``project_root / rel`` that is a link, or ``None``.

    The entries are judged one by one with :func:`entry_is_link`, from the
    first component of ``rel`` down to its parent, and the last component too
    when ``judge_leaf`` is set: a writer that replaces its file atomically
    swaps a link at the leaf for a regular file, while one that opens the file
    in place writes through it. Where a link points does not matter. Nothing
    at or above ``project_root`` is judged; that part of the path belongs to
    the machine, not to the checkout. The answer is the entry relative to
    ``project_root`` with forward slashes.
    """
    if rel.is_absolute() or rel.anchor or ".." in rel.parts or not rel.parts:
        raise ValueError(f"not a path inside the project: {rel.as_posix()!r}")
    parts = rel.parts if judge_leaf else rel.parts[:-1]
    for depth in range(1, len(parts) + 1):
        if entry_is_link(project_root.joinpath(*parts[:depth])):
            return Path(*parts[:depth]).as_posix()
    return None


def refuse_relinked_project_entry(project_root: Path, rel: Path, *, judge_leaf: bool) -> None:
    """Raise :class:`ProjectEntryRelinked` when :func:`relinked_project_entry` finds one."""
    entry = relinked_project_entry(project_root, rel, judge_leaf=judge_leaf)
    if entry is not None:
        raise ProjectEntryRelinked(entry)


def is_project_tier_registered(target_dir: Path, project_memory_dirs) -> bool:
    """``True`` iff ``target_dir`` is in the resolved registered set.

    Both sides expand ``~`` and resolve symlinks so the comparison is
    canonical. Empty / ``None`` registries return ``False`` for any
    project-tier path.

    Raises :class:`~memtomem.errors.ProjectDirUnavailable` when a registered
    directory is a symlink loop (#3987).
    """
    if not project_memory_dirs:
        return False
    target = target_dir.expanduser().resolve()
    registered = {resolve_registered_project_dir(d) for d in project_memory_dirs}
    return target in registered
