"""Directory ownership, worktree detection, and per-root index status stats."""

from __future__ import annotations

import asyncio
import errno
import os
import stat as stat_module
import unicodedata
from collections.abc import Callable, Collection, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from memtomem.chunking.code_languages import NEVER_INDEX_EXTENSIONS
from memtomem.config import (
    categorize_memory_dir,
    memory_dir_kind,
    provider_for_category,
)
from memtomem.storage.sqlite_helpers import WINERROR_CANT_RESOLVE_FILENAME
from memtomem.storage.sqlite_helpers import norm_dir_prefix as _norm_dir_prefix
from memtomem.storage.sqlite_helpers import (
    RootMatchCache,
    fold_path_form,
    resolve_path,
    root_relative_path,
)

if TYPE_CHECKING:
    from memtomem.storage.base import StorageBackend

# Re-exported (not redefined) so the four call sites that import it from this
# module keep working while ``config`` can validate read-only roots with the
# same predicate without importing the engine. See the helper's own docstring.
norm_dir_prefix = _norm_dir_prefix

_GITDIR_PREFIX = "gitdir:"

_GIT_MARKER_LIMIT = 4096

# Errnos and Windows winerrors that ``Path.is_file()`` treats as "not a file"
# (e.g. broken symlink, symlink loop, not-ready drive) rather than an
# unreadable entry (#2964). Everything else (notably ``EACCES`` inside an
# ``r--`` directory) propagates to return 0.
_IGNORED_STAT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})
_IGNORED_STAT_WINERRORS = frozenset({21, 123, WINERROR_CANT_RESOLVE_FILENAME})


def stat_error_means_absent(exc: OSError) -> bool:
    """Whether a failed ``stat`` says the entry is not there.

    ``False`` means the entry could not be checked (``EACCES`` is the usual
    case), which is not an absence: Python 3.12 and 3.13 raise it out of
    ``Path.is_file()`` and ``Path.exists()``, and 3.14 answers ``False`` (#4438).
    """
    return (
        exc.errno in _IGNORED_STAT_ERRNOS
        or getattr(exc, "winerror", None) in _IGNORED_STAT_WINERRORS
    )


StatKind = Literal["file", "dir", "other", "absent", "unchecked"]


def stat_kind(path: str | os.PathLike[str]) -> tuple[StatKind, str | None]:
    """What *path* is, following links, and the error class when that is unknown.

    ``absent`` is exactly what ``Path.exists()``, ``is_file()`` and ``is_dir()``
    answer ``False`` for on Python 3.12 and 3.13: a missing entry, a dangling
    link, a loop, a path the OS cannot encode. ``unchecked`` is everything they
    raise on there, and it is evidence of nothing (#4438).
    """
    try:
        mode = os.stat(path).st_mode
    except ValueError:
        return "absent", None
    except OSError as exc:
        if stat_error_means_absent(exc):
            return "absent", None
        return "unchecked", type(exc).__name__
    if stat_module.S_ISREG(mode):
        return "file", None
    return ("dir" if stat_module.S_ISDIR(mode) else "other"), None


def _read_git_marker(path: Path) -> str | None:
    """The text of a one-line git metadata file, or ``None`` for anything else.

    One guarded descriptor answers every question this module has about such a
    file — is it there, may we read it, is it really a file, how big is it —
    because asking them separately is what kept going wrong. Three review
    rounds each found a different way for a two-probe version (``Path.is_file``
    followed by ``open``) to raise or hang, and each was patched with one more
    ``except`` clause:

    - an embedded NUL raised ``ValueError`` out of ``os.stat``;
    - ``Path.is_file`` ignores only ``ENOENT``, ``ENOTDIR``, ``EBADF`` and
      ``ELOOP``, so an unreadable parent directory raised ``PermissionError``
      (measured — the comment that once called this guard unreachable was
      wrong);
    - a backlink replaced by a FIFO blocked the read forever, with no writer.

    ``O_NONBLOCK`` answers the third, ``fstat`` + ``S_ISREG`` rejects fifos,
    directories and device files by kind rather than by symptom, and the two
    questions are asked of the *same descriptor*, so there is no window for the
    entry to change between them. ``O_BINARY`` matters on Windows, where
    ``os.open`` would otherwise translate line endings; both flags are fetched
    with ``getattr`` because neither exists on every platform.

    The read is bounded at :data:`_GIT_MARKER_LIMIT` and anything longer is
    rejected rather than truncated: a truncated target is a different path, and
    a 40 MB file at a plausible name cost 40 MB of resident memory on every
    discovery walk, status count and audit (measured).
    """
    raw = _read_git_marker_bytes(path)
    return None if raw is None else raw.decode("utf-8", errors="replace")


def _read_git_marker_bytes(path: Path) -> bytes | None:
    """:func:`_read_git_marker` before decoding, for a caller that needs the path it names.

    Decoding with replacement is fine for telling a worktree from a submodule,
    and wrong for a path that is then compared with another: a name that is not
    UTF-8 would come back as a different name.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        if not stat_module.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        raw = os.read(descriptor, _GIT_MARKER_LIMIT + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if len(raw) > _GIT_MARKER_LIMIT:
        return None
    return raw


def _gitdir_target(directory: Path) -> Path | None:
    """The git directory a ``.git`` *file* in ``directory`` points at.

    ``None`` when there is no ``.git`` file (an ordinary checkout has a
    ``.git`` directory), when it cannot be read, or when it does not carry the
    ``gitdir:`` line. A relative target resolves against ``directory``, which
    is what ``git worktree add --relative-paths`` and submodules both write.

    The target is handed to ``Path`` verbatim. Rewriting ``\\`` to ``/`` first
    looks like Windows tolerance but is wrong on POSIX, where a backslash is an
    ordinary filename character: a repository in a directory named ``back\\slash``
    had its worktree go undetected (measured). ``Path`` on Windows is
    ``WindowsPath``, which already accepts either separator.
    """
    # No separate "is it a file?" probe: ``_read_git_marker`` answers that with
    # the same descriptor it reads from, so an ordinary checkout — whose
    # ``.git`` is a *directory* — comes back as ``None`` here, and nothing can
    # change the entry between the two questions.
    head = _read_git_marker(directory / ".git")
    if head is None:
        return None
    line = next((ln for ln in head.splitlines() if ln.strip()), "")
    if not line.strip().lower().startswith(_GITDIR_PREFIX):
        return None
    target = line.strip()[len(_GITDIR_PREFIX) :].strip()
    if not target:
        return None
    admin = Path(target)
    return admin if admin.is_absolute() else directory / admin


def _is_linked_worktree(directory: Path) -> bool:
    """True when ``directory`` is a linked git worktree, not a submodule.

    Decided by what git puts in the administration directory rather than by
    matching directory names, because the name is not stable. Measured with
    git 2.54, the ``gitdir:`` targets are::

        plain checkout        <repo>/.git/worktrees/<name>
        worktree of worktree  <repo>/.git/worktrees/<name>   (the common dir)
        bare repository       <repo>.git/worktrees/<name>    (no ``.git`` segment)
        --relative-paths      ../../.git/worktrees/<name>
        submodule             ../../.git/modules/<path>

    A ``.git``-then-``worktrees`` segment test misses the bare-repository
    layout, and a bare repository need not end in ``.git`` at all. What does
    hold across all three worktree layouts is that the administration
    directory carries a ``gitdir`` backlink naming the checkout it belongs to,
    and that a submodule's carries none. Requiring the backlink to resolve to
    *this* ``.git`` file is the whole test: it identifies worktrees across the
    layouts above, excludes submodules, and stops an unrelated directory from
    borrowing another worktree's administration directory to suppress itself.

    A ``commondir`` check was tried alongside this and removed: every
    administration directory that has the backlink also has ``commondir``, so
    it discriminated nothing — dropping it left the submodule case passing for
    the same reason it passes now.

    Fails closed on anything unexpected — unreadable, malformed, missing —
    which means "not a worktree", i.e. today's behaviour of indexing it.
    """
    admin = _gitdir_target(directory)
    if admin is None:
        return False
    backlink = _read_git_marker(admin / "gitdir")
    if backlink is None:
        return False
    link = next((ln.strip() for ln in backlink.splitlines() if ln.strip()), "")
    if not link:
        return False
    pointed = Path(link)
    if not pointed.is_absolute():
        pointed = admin / pointed
    try:
        # Git recorded one case spelling; the walk may use another (#2499).
        marker = str((directory / ".git").resolve())
        return root_relative_path(str(pointed.resolve()), marker) == ""
    except (OSError, ValueError, RuntimeError):
        # ``RuntimeError``: a symlink loop on the way to the target (3.12).
        # ``ValueError``: an embedded NUL the filesystem never sees.
        return False


def _dangling_worktree_shape(directory: Path) -> bool:
    """True when ``directory``'s ``gitdir:`` target is absent and shaped like a worktree's.

    A worktree created in another filesystem namespace — a container or remote
    sandbox that mounted the repository elsewhere, or a checkout moved without
    ``git worktree repair`` — points at an administration directory that does
    not exist here, so :func:`_is_linked_worktree` has no backlink to read
    (#2487). Its contents are still a copy of a checkout.

    "Absent" is only ``FileNotFoundError`` / ``NotADirectoryError`` from
    ``lstat``. A permission error, an embedded NUL, a symlink loop or any other
    failure is not evidence of absence, so it keeps the fail-closed answer. The
    shape is ``…/.git/worktrees/<name>``: the grandparent must be ``.git``, which
    keeps a submodule whose path starts with ``worktrees`` —
    ``.git/modules/worktrees/<x>`` — indexed. A bare repository's worktree whose
    administration directory is gone is not recognised; that fails closed too.
    """
    admin = _gitdir_target(directory)
    if admin is None:
        return False
    try:
        os.lstat(admin)
    except (FileNotFoundError, NotADirectoryError):
        return admin.parent.name == "worktrees" and admin.parent.parent.name == ".git"
    except (OSError, ValueError):
        return False
    return False


def _is_worktree_checkout(directory: Path) -> bool:
    """The one worktree test every bound uses: a verified backlink or a dangling worktree shape."""
    return _is_linked_worktree(directory) or _dangling_worktree_shape(directory)


def _is_main_checkout(directory: Path) -> bool:
    """True when ``directory/.git`` is a directory — a repository's own checkout.

    A linked worktree's ``.git`` is a file, so it never answers True here.
    Follows symlinks, as git does. Any failure answers False.
    """
    try:
        return stat_module.S_ISDIR(os.stat(directory / ".git").st_mode)
    except (OSError, ValueError):
        return False


_GITFILE_PREFIX = b"gitdir: "


def _marker_path(raw: bytes | None, base: Path, *, prefix: bytes = b"") -> Path | None:
    """The one path a git metadata file names, byte for byte.

    The file is ``prefix``, the path, and a line ending, which is what git
    writes. Anything else is ``None`` instead of a best guess: a second line,
    an empty path, a NUL, bytes the platform cannot decode. Only the line ending
    is trimmed, so a name that ends in a space stays that name, and the bytes go
    through ``os.fsdecode``, so on POSIX a name that is not UTF-8 stays that
    name too. A relative path is relative to ``base``.
    """
    if raw is None:
        return None
    body = raw.rstrip(b"\r\n")
    if prefix:
        if not body.startswith(prefix):
            return None
        body = body[len(prefix) :]
    if not body or b"\n" in body or b"\r" in body or b"\0" in body:
        return None
    try:
        named = Path(os.fsdecode(body))
    except UnicodeDecodeError:
        # Windows decodes strictly: bytes that are no path there name nothing.
        return None
    return named if named.is_absolute() else base / named


def _is_own_directory(path: Path) -> bool | None:
    """Whether ``path`` is a directory in its own right: not a symlink, not a junction.

    ``None`` when it cannot be examined. Absent answers False.
    """
    try:
        status = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError:
        return None
    return stat_module.S_ISDIR(status.st_mode) and not os.path.isjunction(path)


class WorktreeListUnreadable(Exception):
    """A registered repository's record of its worktrees is there and could not be read."""


class WorktreeOwnerAmbiguous(WorktreeListUnreadable):
    """Two registered roots are confirmed for the deepest worktree holding the path.

    A subclass, because the caller is in the same position: the path may
    belong to a project, and which one is not known.
    """


def _is_no_marker(path: Path) -> bool:
    """Whether ``path``, which :func:`_read_git_marker_bytes` gave nothing for, holds no marker.

    True for what is certainly not one: nothing there, a directory, a file over
    the size limit. False for a regular file of a readable size that still
    could not be read, and for anything that cannot be examined. The read
    itself already happened on one descriptor; this second look only sorts a
    failure into "not a worktree" or "cannot tell", and a change between the
    two moves an answer between those and nowhere else.
    """
    try:
        status = os.stat(path)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        # ``ValueError``: an embedded NUL, which no file's name has.
        return True
    except OSError:
        return False
    return not stat_module.S_ISREG(status.st_mode) or status.st_size > _GIT_MARKER_LIMIT


def _same_directory(a: Path, b: Path) -> bool | None:
    """Whether ``a`` and ``b`` name the same directory on disk.

    ``None`` when that could not be checked (``EACCES`` is the usual case), so
    callers do not take an unreadable path for a mismatch. A path that is not
    there, or loops, is no match. Nor is inode 0, which some mounts report for
    every directory.
    """
    try:
        first, second = os.stat(a), os.stat(b)
    except ValueError:
        return False
    except OSError as exc:
        return False if stat_error_means_absent(exc) else None
    return second.st_ino != 0 and os.path.samestat(first, second)


def _without_case(path: Path) -> str:
    folded = unicodedata.normalize("NFC", str(path)).casefold()
    return unicodedata.normalize("NFC", folded)


def _path_at_or_below(path: Path, top: Path) -> bool | None:
    """Whether resolved ``path`` lies at or below resolved ``top``.

    A literal prefix match handles a non-existent tail under ``top``. Where only
    the letter case or the Unicode form of the prefix differs, the disk says
    whether it is the same directory (#4490). ``None`` when it could not be
    asked, so callers never fall back to a shallower match. Any other
    difference is a mismatch without a lookup: a directory elsewhere that
    cannot be read says nothing about ``path``.
    """
    if path.is_relative_to(top):
        return True
    depth = len(top.parts)
    if len(path.parts) < depth:
        return False
    prefix = Path(*path.parts[:depth])
    if _without_case(prefix) != _without_case(top):
        return False
    return _same_directory(prefix, top)


def _worktree_names_admin(top: Path, admin: Path) -> bool | None:
    """Whether ``top/.git`` is a git file naming the administration directory ``admin``.

    Compared as files, not as spellings, so a relative path, a symlinked parent
    or another letter case of the same directory still agree. ``None`` when it
    cannot be told: the file is there and unreadable, or the comparison failed
    for a reason other than a missing directory.
    """
    marker = top / ".git"
    raw = _read_git_marker_bytes(marker)
    if raw is None:
        return False if _is_no_marker(marker) else None
    forward = _marker_path(raw, top, prefix=_GITFILE_PREFIX)
    if forward is None:
        return False
    try:
        return os.path.samefile(forward, admin)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError:
        return None


def linked_worktree_main_root(
    path: Path, main_roots: Iterable[Path], *, strict: bool = False
) -> Path | None:
    """The root in ``main_roots`` whose repository has a linked worktree holding ``path``.

    For project memory, not for indexing: it decides which registered project
    a directory outside all of them belongs to, so the question is asked from
    the side that is already trusted. Each root in ``main_roots`` is a
    registered project. If it is its repository's main checkout
    (``<root>/.git`` is a directory), git keeps that repository's linked
    worktrees in ``<root>/.git/worktrees/<name>/gitdir``, one file per
    worktree, naming the worktree's own ``.git`` file. ``path`` belongs to the
    root when it is at or below such a worktree's top and the worktree's
    ``.git`` file names that same administration directory.

    Nothing in ``path``'s own directory can claim a project: a ``.git`` file
    there counts only where the registered repository already lists the
    directory. The second half removes a stale listing — a worktree deleted
    without ``git worktree prune`` whose path now holds something else. That
    makes the rule the one git applies: a directory git itself treats as this
    repository's worktree is this project's. It is not a stronger rule than
    that. A directory put at a listed path, with a ``.git`` file naming the
    listed administration directory, is the worktree as far as git and this
    function can tell.

    A root that is not a main checkout lists nothing: a project registered
    above its repository or in a subdirectory of it, a bare repository, a
    checkout whose git directory is elsewhere. So does one whose ``.git``,
    ``.git/worktrees`` or record directory is a symlink or a junction. Git
    follows those; this does not, because two registered roots that reach one
    administration directory would both be confirmed for the same worktree,
    and which of them answered would depend on the order they are listed in.
    Read from each root's own directories, a worktree has one owner as far as
    links go. Any other way two roots reach one administration directory, a
    bind mount for one, is caught by what it does: when two roots are confirmed
    for the deepest worktree holding ``path``, neither answers. With ``strict``
    that raises :class:`WorktreeOwnerAmbiguous`; without, the answer is
    ``None``.

    A list, a record or a worktree's ``.git`` file that is there and cannot be
    read is a different case from one that is absent: ``path`` may or may not
    be a worktree of that project. With ``strict`` that raises
    :class:`WorktreeListUnreadable` when it could change the answer, because
    the caller is about to read with a filter for which "no project" means
    every project. It could when the worktree it belongs to cannot be placed
    (the list, a record, or the directory a record names), and when it is the
    ``.git`` file of a worktree deeper than the deepest one confirmed. A
    confirmed worktree is the answer whatever could not be read above it, so
    the order of ``main_roots`` never matters. Without ``strict`` the same
    condition answers ``None``, not the shallower worktree that was confirmed:
    a write is placed by this answer too, and must not land in a project the
    directory may not belong to.

    ``path`` must already be resolved. The deepest worktree top wins, as the
    deepest registered root does for containment.
    """
    found = linked_worktree_owner(path, main_roots, strict=strict)
    return None if found is None else found[0]


def linked_worktree_owner(
    path: Path, main_roots: Iterable[Path], *, strict: bool = False
) -> tuple[Path, Path] | None:
    """:func:`linked_worktree_main_root` with the top of the worktree it found.

    ``(root, top)``. ``path`` can be below ``top``, and a separate repository
    inside a worktree is: a caller that asks about a repository, not about a
    directory, has to compare ``top`` with that repository's own root.
    """
    best: tuple[Path, Path] | None = None
    best_depth = -1
    # Something whose worktree cannot be placed, and the deepest worktree
    # holding ``path`` whose ``.git`` file could not be read.
    unplaced = False
    unreadable_depth = -1
    # A second root confirmed for the deepest worktree found so far.
    contested = False
    seen: set[Path] = set()
    for root in main_roots:
        if root in seen:
            continue
        seen.add(root)
        worktrees = root / ".git" / "worktrees"
        own = _is_own_directory(root / ".git")
        if own:
            own = _is_own_directory(worktrees)
        if own is None:
            unplaced = True
        if not own:
            continue
        try:
            with os.scandir(worktrees) as entries:
                names = sorted(
                    entry.name
                    for entry in entries
                    if not entry.is_symlink() and not entry.is_junction()
                )
        except (FileNotFoundError, NotADirectoryError):
            continue
        except (OSError, ValueError):
            unplaced = True
            continue
        for name in names:
            admin = worktrees / name
            backlink = admin / "gitdir"
            raw = _read_git_marker_bytes(backlink)
            if raw is None:
                unplaced = unplaced or not _is_no_marker(backlink)
                continue
            marker = _marker_path(raw, admin)
            if marker is None or marker.name != ".git":
                continue
            try:
                # Strictly: a part of the way that cannot be examined would
                # otherwise come back as its spelling and compare as "not here".
                top = marker.parent.resolve(strict=True)
            except (FileNotFoundError, NotADirectoryError, ValueError):
                # No such directory, so nothing is in it.
                continue
            except (OSError, RuntimeError):
                # ``RuntimeError``: a symlink loop on the way (3.12).
                unplaced = True
                continue
            under = _path_at_or_below(path, top)
            if under is False:
                continue
            depth = len(top.parts)
            if under is None:
                unreadable_depth = max(unreadable_depth, depth)
                continue
            confirmed = _worktree_names_admin(top, admin)
            if confirmed is None:
                unreadable_depth = max(unreadable_depth, depth)
            elif confirmed and depth > best_depth:
                best = (root, top)
                best_depth = depth
                contested = False
            elif confirmed and depth == best_depth and best is not None and root != best[0]:
                contested = True
    if unplaced or unreadable_depth > best_depth:
        if strict:
            raise WorktreeListUnreadable
        return None
    if contested:
        if strict:
            raise WorktreeOwnerAmbiguous
        return None
    return best


#: Memo for one walk, purge or audit. Keys are ``(fact, directory)`` and hold
#: only facts about a directory that do not depend on which bound asked, so one
#: memo is safe across every bound :func:`_under_nested_worktree` uses.
WorktreeMemo = dict[tuple[str, str], bool]


def _memo_fact(
    cache: WorktreeMemo | None, fact: str, directory: Path, probe: Callable[[Path], bool]
) -> bool:
    if cache is None:
        return probe(directory)
    key = (fact, str(directory))
    known = cache.get(key)
    if known is None:
        known = probe(directory)
        cache[key] = known
    return known


class IndexRoots:
    """One run's configured index roots, each normalised at most once.

    The exclusion check asks the same two questions about every root for every
    file — its :func:`norm_dir_prefix` (ownership) and its plain resolved path
    (root-relative exclude keys, the worktree bound) — so a walk over N files
    and R roots resolved N×R paths (#2966). This memo answers each question the
    first time it is asked, at the call site and in the root order that asked
    it, and keeps only answers that were successfully computed.

    A computation that raises caches nothing and propagates its own exception,
    so the next file asks again and raises afresh. That is what keeps the
    secret denylist fail-closed: a root whose resolution raises (an ``OSError``)
    fails every file that reaches it, exactly as it did before the memo, and no
    failure is stored, replayed or read back as "not excluded". A root that is a
    symlink loop does not raise: it resolves as on 3.13+ and is remembered like
    any other answer (#2843). Nothing is computed at construction, so a walk
    that reaches no candidate file never touches a root at all.

    The lifetime is one walk, like :data:`WorktreeMemo`: a root whose symlink is
    retargeted mid-walk is seen as it was when first asked, and the next walk
    builds a new memo. The methods do not await, so the concurrent workers of
    one asyncio run can share it.
    """

    __slots__ = ("dirs", "_prefixes", "_resolved", "_managed_dirs")

    def __init__(self, dirs: Iterable[str | Path]) -> None:
        self.dirs: tuple[str | Path, ...] = tuple(dirs)
        # WindowsPath equality folds case even in a case-sensitive directory.
        # Keep each spelling's answer independent until it has been checked.
        self._prefixes: dict[str, str] = {}
        self._resolved: dict[str, Path] = {}
        self._managed_dirs: dict[str, bool] = {}

    def prefixes(self) -> list[str]:
        """``norm_dir_prefix`` of each root, in order."""
        out: list[str] = []
        for d in self.dirs:
            key = str(d)
            known = self._prefixes.get(key)
            if known is None:
                known = norm_dir_prefix(d)
                self._prefixes[key] = known
            out.append(known)
        return out

    def resolve_dir(self, d: str | Path) -> Path:
        """``resolve_path(Path(d).expanduser())``, remembered when it succeeds.

        A root that is a symlink loop succeeds: 3.12's ``RuntimeError`` gives
        way to the path ``realpath`` stops at, as 3.13+ return (#2843).
        """
        key = str(d)
        known = self._resolved.get(key)
        if known is None:
            known = resolve_path(Path(d).expanduser())
            self._resolved[key] = known
        return known

    def managed_dir(self, directory: Path, judge: Callable[[Path], bool]) -> bool:
        """``judge(directory)``, asked once per directory in this walk.

        ``directory`` is a source's resolved parent and ``judge`` is
        ``IndexEngine.is_managed_source``: the indexer asks it to choose where
        a file's lock lives, and a walk asks about the same few directories
        for every file in them. Kept under the same rules as the two per-root
        answers: a ``judge`` that raises stores nothing.
        """
        key = str(directory)
        known = self._managed_dirs.get(key)
        if known is None:
            known = judge(directory)
            self._managed_dirs[key] = known
        return known


#: "Ownership was not computed by the caller" — distinct from ``None``, which
#: is a computed answer (an orphan source no configured root owns).
_OWNER_NOT_COMPUTED: Any = object()


def resolve_owning_memory_dir(
    source_path: str | Path,
    configured_dirs: Iterable[str | Path] | IndexRoots,
    *,
    resolved: bool = False,
    root_prefixes: Sequence[str] | None = None,
    memo: RootMatchCache | None = None,
) -> Path | None:
    """Return the configured ``memory_dir`` that contains ``source_path``.

    Returns ``None`` for orphan sources — files indexed in the past but
    whose owning dir is no longer in the configured list (typical after
    a user removes a dir without purging its chunks). The Web UI surfaces
    these in the General view so they don't disappear.

    When configured dirs are nested (e.g. ``~/work`` and
    ``~/work/notes``), the longest-matching prefix wins so the source is
    attributed to the most specific grouping the user explicitly added.

    ``root_prefixes`` is ``norm_dir_prefix`` of each entry of
    ``configured_dirs``, in the same order. A caller that asks for many files
    under one set of roots passes it so each root is normalised once, not once
    per file (#2964); the lookup and its first-longest tie-break are unchanged.
    Passing an :class:`IndexRoots` as ``configured_dirs`` does the same through
    that walk's memo (#2966).
    """
    from memtomem.storage.sqlite_helpers import fold_path_form, norm_path

    if isinstance(configured_dirs, IndexRoots):
        dirs = list(configured_dirs.dirs)
        prefixes = configured_dirs.prefixes() if root_prefixes is None else root_prefixes
    else:
        dirs = list(configured_dirs)
        prefixes = [norm_dir_prefix(d) for d in dirs] if root_prefixes is None else root_prefixes
    target = (
        fold_path_form(str(source_path)) if resolved else norm_path(Path(source_path).expanduser())
    )
    by_prefix: dict[str, str | Path] = {}
    for d, prefix in zip(dirs, prefixes, strict=True):
        by_prefix.setdefault(prefix, d)
    owner = _longest_owning_prefix(target, by_prefix, memo=memo)
    return Path(by_prefix[owner]).expanduser() if owner is not None else None


def _under_nested_worktree(
    file_path: Path,
    memory_dirs: Iterable[str | Path] | IndexRoots,
    cache: WorktreeMemo | None = None,
    *,
    resolved: bool = False,
    walk_root: Path | None = None,
    root_prefixes: Sequence[str] | None = None,
    owning: Path | None = _OWNER_NOT_COMPUTED,
    memo: RootMatchCache | None = None,
) -> bool:
    """True when a git worktree sits between ``file_path`` and its bound.

    A git worktree nested inside something indexed is a near-copy of a checkout,
    so every source file would be stored twice (#2474). The bound is, in order:

    1. **The owning configured root** — ``resolve_owning_memory_dir``, longest
       prefix. Registering a worktree as its own memory dir makes it the owning
       root, and a bound is never tested itself, so it is indexed again. This is
       the durable override.
    2. **The walk root** — the directory an explicit walk (``mm index <dir>``,
       ``mem_index``, the web index routes) started from, when the file is under
       it and no configured root owns it. Walking an unowned worktree itself
       indexes it for that run.
    3. **The enclosing repository** — otherwise: a single file, the debounce
       drain a hook feeds, budget migration, purge, the CRUD guard. The bound is
       the nearest ancestor whose ``.git`` is a directory; with none, nothing is
       excluded (#2486).

    Every bound uses the same worktree test, :func:`_is_worktree_checkout`, and
    none checks which repository a worktree belongs to — proving membership
    either guessed from names or left a dangling worktree indexed through a
    hook edit and unclaimed by purge. So a worktree of an unrelated repository
    placed inside a checkout is skipped too, as it always was under a root.

    Paths are resolved before any ancestry is computed, so a symlinked ancestor
    gives the same answer whichever caller asks. A file or bound that cannot be
    resolved excludes nothing from this layer; the ownership lookup itself
    raises on a path it cannot resolve, as the other exclusion layers in
    :func:`_path_is_excluded` do, so that failure never reads as "not excluded".

    ``cache`` memoises directory facts for one walk, purge or audit (see
    :data:`WorktreeMemo`). It is deliberately not process-wide: a long-running
    server would otherwise never notice a worktree added after startup, and
    would keep skipping one that was removed.

    ``root_prefixes`` is passed through to :func:`resolve_owning_memory_dir`.
    ``owning`` is that function's answer when the caller already has it —
    ``None`` included, which means "no root owns this file", not "unknown".
    With an :class:`IndexRoots`, the owning root's resolution comes from the
    walk's memo; a failure is still caught here like any other.
    """
    if owning is _OWNER_NOT_COMPUTED:
        owning = resolve_owning_memory_dir(
            file_path, memory_dirs, root_prefixes=root_prefixes, resolved=resolved, memo=memo
        )
    roots = memory_dirs if isinstance(memory_dirs, IndexRoots) else None
    try:
        target = file_path if resolved else Path(file_path).expanduser().resolve()
        if owning is not None:
            bound: Path | None = (
                roots.resolve_dir(owning)
                if roots is not None
                else Path(owning).expanduser().resolve()
            )
        elif walk_root is not None:
            bound = Path(walk_root).expanduser().resolve()
        else:
            bound = None
        if bound is not None:
            suffix = root_relative_path(str(target), str(bound), memo=memo)
            if suffix is None:
                if owning is not None:
                    return False
                bound = None
            else:
                rel = Path(suffix)
    except (OSError, ValueError, RuntimeError):
        return False

    if bound is not None:
        between = [bound.joinpath(*rel.parts[:depth]) for depth in range(1, len(rel.parts))]
    else:
        between = []
        for parent in target.parents:
            if _memo_fact(cache, "checkout", parent, _is_main_checkout):
                break
            between.append(parent)
        else:
            return False
        between.reverse()
    return any(_memo_fact(cache, "worktree", d, _is_worktree_checkout) for d in between)


def _dir_creation_time_iso(p: Path) -> str | None:
    """OS filesystem creation time (ISO-8601 UTC) or ``None`` if dir missing.

    Prefers ``st_birthtime`` (macOS / Windows always; Linux 3.12+ on
    ext4/btrfs/xfs with statx). Falls back to ``st_ctime`` on older Linux
    setups — ``st_ctime`` there is metadata-change time, so it can shift on
    ``chmod`` / ``chown``. Acceptable for sort ordering since it's monotonic
    for newly-created dirs in normal workflows.
    """
    try:
        st = p.stat()
    except OSError:
        return None
    ts = getattr(st, "st_birthtime", None)
    if ts is None:
        ts = st.st_ctime
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _longest_owning_prefix(
    target: str, prefixes: Iterable[str], *, memo: RootMatchCache | None = None
) -> str | None:
    """Return the deepest directory containing ``target``, keeping the first spelling on ties.

    ``target`` is a :func:`norm_path` string, or a stored key in its
    :func:`fold_path_form` for the callers that judge indexed sources (#2878).
    ``prefixes`` are :func:`norm_dir_prefix` strings. Both are computed by the
    caller so a loop over many sources normalises each path once. This is the longest-prefix rule of
    :func:`resolve_owning_memory_dir`, which the Sources tree uses, applied to
    strings that are already normalised. The status counts use it so that each
    source belongs to exactly one root. (#2524)
    """
    best: str | None = None
    best_depth = -1
    for prefix in prefixes:
        depth = prefix.count(os.sep)
        if depth > best_depth and root_relative_path(target, prefix, memo=memo):
            best, best_depth = prefix, depth
    return best


def _bucket_prefix(prefix: str, prefixes: Iterable[str], memo: RootMatchCache) -> str:
    """Use the first configured spelling when a directory is listed more than once."""
    return next((p for p in prefixes if root_relative_path(prefix, p, memo=memo) == ""), prefix)


def swept_on_remove(
    target: str,
    removed_prefix: str,
    surviving_prefixes: Iterable[str],
    *,
    memo: RootMatchCache | None = None,
) -> bool:
    """True when removing the root at ``removed_prefix`` should delete ``target``.

    A stored key may have lost its original spelling when folded to NFC.
    Only the literal form-folded prefix can authorize deletion (#2878).
    A surviving root can also protect rows through a case alias, even when
    directory identity is temporarily unavailable (#2534).
    """
    folded = fold_path_form(target)
    if not folded.startswith(os.path.join(fold_path_form(removed_prefix), "")):
        return False

    for root in surviving_prefixes:
        if folded.startswith(os.path.join(fold_path_form(root), "")):
            return False
        if root_relative_path(target, root, memo=memo, allow_unknown=True):
            return False
    return True


def remove_sweeps_nothing(removed_prefix: str, surviving_prefixes: Iterable[str]) -> bool:
    """True when a surviving root contains the whole removed root.

    Otherwise the exclusive chunk count is an estimate: the sweep also
    preserves rows attributed to the removed root through a case alias.
    """
    return any(root_relative_path(removed_prefix, p) is not None for p in surviving_prefixes)


def _count_files_on_disk(
    p: Path,
    extensions: frozenset[str],
    memory_dirs: Iterable[str | Path] = (),
    *,
    root_prefixes: Sequence[str] | None = None,
) -> int:
    """Count regular files under ``p`` whose suffix is in ``extensions``.

    Uses an iterative :func:`os.scandir` DFS matching the traversal scope of
    ``index_path(recursive=True)`` (``p.rglob("*")``), modulo user exclude
    patterns (left out here so the web status fetch stays fast for the dominant
    case — users will hit Reindex anyway, and the badge is informational).
    Unreadable subdirectories skipped by ``os.scandir`` are ignored, while any
    per-entry ``os.stat`` error (outside broken-symlink/loop errnos) or root
    ``scandir`` failure propagates to the outer handler and returns 0 —
    enforcing the #2964 zero-on-unreadable contract explicitly across Python
    3.12–3.14+ so the badge reads "0 files" rather than crashing or reporting
    a partial count.

    Nested worktree checkouts *are* excluded, unlike user patterns: the web
    Sources panel renders a non-zero count with no chunks as
    "{N} files · not indexed", so a root whose only remaining files are a
    worktree copy would read as work the indexer refuses to do (#2474).

    ``memory_dirs`` must be *every* configured root, not just ``p``. The skip
    only applies to a worktree nested under the root that owns the file, so a
    worktree the user explicitly registered is owned by itself and is indexed.
    A caller that passes none falls back to ``[p]``. Worktrees nested under
    ``p`` are still skipped, but files owned by any other nested root are
    counted, because that root cannot be seen (see below).

    The count is exclusive: a file counts only when ``p`` is its longest-prefix
    owner among ``memory_dirs``, the same rule :func:`memory_dir_stats` applies
    to indexed sources. A file under a more specific configured root counts for
    that root, and so does a registered worktree nested in ``p``. Because the
    walk starts at ``resolve_path(p)`` and never descends directory symlinks,
    ``fold_path_form(entry.path)`` equals :func:`norm_path` for regular files;
    file symlinks and descendants of Windows junctions fall back to
    :func:`norm_path`, which is the key that storage uses. So a symlink in
    ``p`` that points into another root is not counted for ``p``. The target
    file is counted under the root that owns it, which is the root its source
    row is attributed to (#2524). This is a count of directory entries, not of
    distinct files: a file and a link to it inside the same root count twice.

    ``root_prefixes`` is ``norm_dir_prefix`` of every entry in ``memory_dirs``.
    :func:`memory_dir_stats` passes it so a status request normalises each
    root once, not once per root. When it is omitted, the prefixes are
    computed here.
    """
    from memtomem.storage.sqlite_helpers import fold_path_form, norm_path

    normalized_extensions = frozenset(ext.lower() for ext in extensions) - NEVER_INDEX_EXTENSIONS
    if not normalized_extensions:
        return 0
    worktree_cache: WorktreeMemo = {}
    configured = list(memory_dirs)
    roots = configured or [p]
    own_prefix = norm_dir_prefix(p)
    # One prefix per entry of ``roots``, in order, for the ownership lookup the
    # worktree check makes per file. Before #2964 it normalised every root again
    # for every file, which was most of a status request's time.
    roots_prefixes = (
        list(root_prefixes)
        if root_prefixes is not None and configured
        else [norm_dir_prefix(r) for r in roots]
    )
    prefixes = list(roots_prefixes)
    memo = RootMatchCache()
    own_prefix = _bucket_prefix(own_prefix, prefixes, memo)
    if own_prefix not in prefixes:
        prefixes.append(own_prefix)
    try:
        scan_root = str(resolve_path(p))
        count = 0
        # Iterative DFS matching the traversal scope of ``IndexEngine.discover_indexable_files``:
        #   - ``entry.is_dir(follow_symlinks=False)`` is the sole descent
        #     predicate so Windows junctions behave identically to ``rglob``;
        #   - ``via_junction`` propagates through descendants of a junction so
        #     their ownership keys fall back to ``norm_path()``;
        #   - unreadable subdirectories are skipped, while per-entry ``os.stat``
        #     enforces the #2964 ``OSError -> 0`` contract explicitly across
        #     Python 3.12–3.14+.
        stack: list[tuple[str, bool]] = [(scan_root, False)]
        while stack:
            cur_dir, via_junction = stack.pop()
            try:
                it = os.scandir(cur_dir)
            except OSError:
                if cur_dir == scan_root:
                    raise
                continue
            with it:
                for entry in it:
                    # Run ``os.stat`` before descent and before the suffix
                    # check so any unreadable entry — file or subdirectory
                    # inside a ``0o444`` directory where ``d_type`` alone would
                    # not raise ``EACCES`` — zeroes the count (#2964). Broken
                    # symlinks / loops (``_IGNORED_STAT_ERRNOS`` / Windows
                    # ``_IGNORED_STAT_WINERRORS``) are skipped to match
                    # ``Path.is_file()``.
                    try:
                        st = os.stat(entry.path)
                    except OSError as exc:
                        if stat_error_means_absent(exc):
                            continue
                        raise
                    if entry.is_dir(follow_symlinks=False):
                        child_via_junction = via_junction or entry.is_junction()
                        stack.append((entry.path, child_via_junction))
                        continue
                    if not stat_module.S_ISREG(st.st_mode):
                        continue
                    if Path(entry.name).suffix.lower() not in normalized_extensions:
                        continue
                    entry_path = Path(entry.path)
                    key = (
                        norm_path(entry_path)
                        if (via_junction or entry.is_symlink())
                        else fold_path_form(entry.path)
                    )
                    if _longest_owning_prefix(key, prefixes, memo=memo) != own_prefix:
                        continue
                    if _under_nested_worktree(
                        entry_path, roots, worktree_cache, root_prefixes=roots_prefixes, memo=memo
                    ):
                        continue
                    count += 1
        return count
    except OSError:
        return 0


async def _resolved_zero() -> int:
    """Awaitable that resolves to 0 — used for missing dirs in the
    ``asyncio.gather`` slot so the result list stays positionally
    aligned with ``memory_dirs``."""
    return 0


def _distinct_sorted(values: Iterable[str | None]) -> list[str | None]:
    """Distinct namespaces in stable sort order, ``None`` (untagged) last."""
    return sorted(set(values), key=lambda x: (x is None, x or ""))


async def memory_dir_stats(
    storage: "StorageBackend",
    memory_dirs: Iterable[str | Path],
    *,
    supported_extensions: frozenset[str] | None = None,
    hidden_reasons: Callable[[Path], Collection[str]] | None = None,
) -> list[dict[str, object]]:
    """Return per-dir index status for each configured ``memory_dir``.

    Shape: ``[{path, chunk_count, source_file_count, hidden_chunk_count,
    hidden_source_file_count, held_chunk_count, held_source_file_count,
    project_local_chunk_count, project_local_source_file_count, file_count,
    exists, category, provider, kind, created_at, last_indexed}]`` in the same
    order as ``memory_dirs``. Drives the web UI's "(N chunks)" / "(not
    indexed)" badges so users can see which dirs need a manual reindex
    (the running watcher only reacts to fs events, so files that landed
    while the server was down stay invisible until a forced re-walk;
    the opt-in :attr:`~memtomem.config.IndexingConfig.startup_backfill`
    flag covers the same gap on startup for users who explicitly enable
    it). ``category`` is provided by
    :func:`~memtomem.config.categorize_memory_dir` and ``provider`` by
    :func:`~memtomem.config.provider_for_category`, so the Web UI can
    build a vendor → product tree without maintaining its own regex or
    mapping. RFC #304 Phase 1.

    ``created_at`` is the OS filesystem creation time (ISO-8601 UTC,
    ``None`` for missing dirs); ``last_indexed`` is the max
    ``chunks.updated_at`` over the source files the dir owns, leaving out those
    a more specific configured root owns (``None`` when it owns no chunks). Both feed the Web UI sort dropdown that
    appears once a product leaf has ≥ 6 entries.

    When ``supported_extensions`` is provided, each existing dir is also
    walked with ``rglob`` to count files matching one of those suffixes —
    that's ``file_count`` in the response. The walk runs in worker
    threads via ``asyncio.gather`` so 28+ dirs don't serialize on disk
    I/O. Without ``supported_extensions``, ``file_count`` is 0 — keeps
    the existing test fixtures (which call this function directly without
    a config) working unchanged.

    Aggregation: one ``get_source_files_with_counts()`` call over the
    whole ``chunks`` table, bucketed in Python by normalised-path prefix
    — avoids N LIKE queries for large dir lists. Counts are exclusive:
    each source goes to its longest-prefix owner only, the rule the
    Sources tree groups by, so a parent root does not count what a
    nested root owns. Per-root numbers of distinct roots can be summed;
    one root listed twice reports the same numbers in both entries
    (#2524). ``kind`` is provided
    by :func:`~memtomem.config.memory_dir_kind` so the Web UI can split
    the Sources page into Memory and General views from the same
    response shape.

    ``hidden_reasons`` maps a source path to why the Sources tree does not
    list it, as :meth:`memtomem.web.source_visibility.SourceVisibility.check`
    answers for ``GET /api/sources``: ``"held"`` (held or pending, #2561),
    ``"scope"`` (the ``project_local`` tier, #2567), both, or neither. A hidden
    source still counts toward ``chunk_count`` and ``source_file_count``,
    which stay totals of what the root owns in the index. The reasons overlap
    (a held draft has both), so each is counted whole and the union once:

    - ``hidden_*``: every source with any reason. Totals minus hidden are
      what the tree lists for the root.
    - ``held_*``: every held or pending source, drafts included.
    - ``project_local_*``: every ``project_local`` source, held or not.

    Without ``hidden_reasons`` all three are 0.
    """
    rows = await storage.get_source_files_with_counts()
    dir_list = list(memory_dirs)
    prefixes = [norm_dir_prefix(d) for d in dir_list]
    memo = RootMatchCache()

    file_counts: list[int]
    if supported_extensions:
        file_counts = await asyncio.gather(
            *[
                asyncio.to_thread(
                    _count_files_on_disk,
                    Path(d).expanduser(),
                    supported_extensions,
                    dir_list,
                    root_prefixes=prefixes,
                )
                if Path(d).expanduser().exists()
                else _resolved_zero()
                for d in dir_list
            ]
        )
    else:
        file_counts = [0] * len(dir_list)

    # Each source is credited to its longest-prefix owner only, so a parent
    # root's numbers leave out what a nested root owns. The Sources tree groups
    # files by the same rule (#2524). Roots that share a prefix, like one path
    # listed in two tiers, read the same bucket.
    # Bucket: [chunks, sources, last_updated, hidden chunks, hidden sources,
    # held chunks, held sources, project_local chunks, project_local sources].
    buckets: dict[str, list[Any]] = {prefix: [0, 0, None, 0, 0, 0, 0, 0, 0] for prefix in prefixes}
    for row in rows:
        # row = (Path, chunk_count, last_updated, namespaces, ...)
        source_path, count, last_updated = row[0], row[1], row[2]
        # Use the stored key even if the path has since become a symlink (#2878).
        owner = _longest_owning_prefix(fold_path_form(str(source_path)), prefixes, memo=memo)
        if owner is None:
            continue
        bucket = buckets[owner]
        bucket[0] += count
        bucket[1] += 1
        if last_updated is not None and (bucket[2] is None or last_updated > bucket[2]):
            bucket[2] = last_updated
        reasons = hidden_reasons(source_path) if hidden_reasons is not None else ()
        if reasons:
            bucket[3] += count
            bucket[4] += 1
        if "held" in reasons:
            bucket[5] += count
            bucket[6] += 1
        if "scope" in reasons:
            bucket[7] += count
            bucket[8] += 1

    out: list[dict[str, object]] = []
    for d, prefix, file_count in zip(dir_list, prefixes, file_counts):
        dir_path = resolve_path(Path(d).expanduser())
        exists = dir_path.exists()
        (
            chunk_count,
            source_file_count,
            max_last_updated,
            hidden_chunks,
            hidden_sources,
            held_chunks,
            held_sources,
            local_chunks,
            local_sources,
        ) = buckets[_bucket_prefix(prefix, prefixes, memo)]

        category = categorize_memory_dir(d)
        out.append(
            {
                # Return the resolved form so per-row keys match the
                # sibling ``/api/memory-dirs/*`` and ``/api/config``
                # endpoints (all use ``str(Path(p).expanduser().resolve())``).
                # Reverting to expanduser-only makes Web UI badge lookup
                # miss tilde- or symlink-prefixed entries (#666).
                "path": str(dir_path),
                "chunk_count": chunk_count,
                "source_file_count": source_file_count,
                "hidden_chunk_count": hidden_chunks,
                "hidden_source_file_count": hidden_sources,
                "held_chunk_count": held_chunks,
                "held_source_file_count": held_sources,
                "project_local_chunk_count": local_chunks,
                "project_local_source_file_count": local_sources,
                "file_count": file_count,
                "exists": exists,
                "category": category,
                "provider": provider_for_category(category),
                "kind": memory_dir_kind(d),
                "created_at": _dir_creation_time_iso(dir_path) if exists else None,
                "last_indexed": max_last_updated,
            }
        )
    return out
