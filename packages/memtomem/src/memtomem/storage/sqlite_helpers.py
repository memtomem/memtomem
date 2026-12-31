"""Shared utility functions for the SQLite backend."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import struct
import sys
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from fnmatch import fnmatch
from functools import cache, lru_cache
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote

from memtomem.models import NamespaceFilter, has_namespace_prefix


@contextmanager
def read_snapshot(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    # The leased connection cannot be reused while the deferred read snapshot is open.
    owned = not db.in_transaction
    if owned:
        db.execute("BEGIN")
    try:
        yield db
    finally:
        if owned:
            db.rollback()


def serialize_f32(vector: list[float]) -> bytes:
    """Pack a float vector into raw bytes for sqlite-vec."""
    return struct.pack(f"{len(vector)}f", *vector)


def deserialize_f32(data: bytes) -> list[float]:
    """Unpack raw bytes back to a float vector."""
    n = len(data) // 4
    return list(struct.unpack(f"{n}f", data))


# Whether a path key folds Unicode normalisation forms. Read at call time, so
# tests can force either answer on any platform. See :func:`fold_path_form`.
FOLDS_UNICODE_FORMS = sys.platform == "darwin"


def fold_path_form(path: str) -> str:
    """Fold a path string to NFC where the filesystem treats NFC and NFD as one.

    macOS volumes (APFS, HFS+) do not distinguish the forms, so ``café`` typed
    in NFC and ``café`` stored in NFD name one directory there, and the key has
    to fold them or the two spellings of one file never compare equal (#235).

    Linux and Windows filesystems (ext4, NTFS) keep the forms apart: they can be
    two directories, and the NFD one is reachable only by its own bytes. Folding
    there makes the key the address of a different path. A file under an NFD
    directory was stored under an NFC path that does not exist, so the orphan
    scan confirmed it missing and cleanup deleted live chunks; an NFC and an NFD
    sibling shared one key, so indexing either replaced the other's chunks
    (#2544). There the resolved spelling is already the one on disk, and it is
    returned unchanged.

    The answer is per platform, not per volume: a volume that keeps the forms
    apart mounted on macOS (NFS, FUSE ext4) is still folded, as before, and a
    folding one mounted on Linux (ext4 ``casefold``, SMB from a Mac) is not, so
    two spellings of one file can be keyed twice there. Asking each volume
    would mean probing directories memtomem may not write to.
    """
    return unicodedata.normalize("NFC", path) if FOLDS_UNICODE_FORMS else path


def resolve_path(p: Path) -> Path:
    """``p.resolve()`` without Python 3.12's ``RuntimeError`` for a symlink loop.

    3.12 computes ``os.path.realpath`` and raises when that result fails
    ``stat()`` with a symlink-loop error; the result is returned instead, so
    it is a path that cannot be opened. 3.13+ return their own ``realpath``.
    The two algorithms differ past a loop, so a loop is not promised the same
    answer on every Python, nor the same answer when resolved twice (#2835).
    """
    try:
        return p.resolve()
    except RuntimeError:
        return Path(os.path.realpath(p))


def same_resolution(first: PurePath, second: PurePath) -> bool:
    """Whether two resolutions of a path name the same entry, letter case included.

    ``PureWindowsPath`` equality ignores case, but a case-sensitive Windows
    directory holds ``a.md`` and ``A.md`` as two files (#4251, #4300). Comparing
    ``parts`` keeps case there and agrees with ``Path`` equality on POSIX.
    """
    return first.parts == second.parts


def open_storage_db_path(
    storage: object | None,
    configured_path: str | Path,
) -> Path:
    """Return the opened DB path for *storage*, else resolve *configured_path*.

    Prefers ``storage.store_file_path`` (the writer's ``PRAGMA database_list``
    file, absolute and symlink-resolved at open time). For an open in-memory
    store (``storage.db_path == Path(":memory:")``), returns ``Path(":memory:")``.
    Falls back to resolving *configured_path* when *storage* is absent, closed,
    or a test double without real ``Path`` attributes (#4061).
    """
    store_file = getattr(storage, "store_file_path", None)
    if isinstance(store_file, Path):
        return store_file
    opened = getattr(storage, "db_path", None)
    if isinstance(opened, Path):
        if str(opened) == ":memory:":
            return opened
        opened_path = getattr(storage, "_opened_path", None)
        if isinstance(opened_path, Path) and opened_path is opened:
            return resolve_path(opened)
    return resolve_path(Path(configured_path).expanduser())


def open_storage_identity_path(
    storage: object | None,
    configured_path: str | Path,
) -> Path | None:
    """Return the opened DB file path for store-identity digests, or ``None``.

    Returns ``None`` when *storage* is an open non-file store (``:memory:``)
    so callers never stat a literal ``:memory:`` file in the working directory
    (#4061).
    """
    path = open_storage_db_path(storage, configured_path)
    if str(path) == ":memory:":
        return None
    if (
        isinstance(getattr(storage, "_opened_path", None), Path)
        and getattr(storage, "store_file_path", None) is None
    ):
        return None
    return path


# Windows reports a link that loops as ERROR_CANT_RESOLVE_FILENAME, not
# ``ELOOP``; 3.12's ``Path.resolve()`` raised for both.
WINERROR_CANT_RESOLVE_FILENAME = 1921


def is_link_loop(path: Path) -> bool:
    """True when following ``path`` fails as a symlink loop does.

    The kernel's answer, so a loop that a later ``..`` in the spelling would
    lexically erase from a non-strict resolution is still seen. A chain of more
    links than the kernel follows answers the same way.
    """
    try:
        os.stat(path)
    except OSError as exc:
        return (
            exc.errno == errno.ELOOP
            or getattr(exc, "winerror", None) == WINERROR_CANT_RESOLVE_FILENAME
        )
    return False


def _resolve_up_to_loop_once(path: Path) -> Path:
    """Resolve ``path`` component-by-component, expanding a symlink loop at most once.

    ``resolve_path`` / ``os.path.realpath`` is not idempotent when a symlink
    loop's target adds a path component (e.g. ``memories.local ->
    memories.local/extra``): each resolution appends another ``extra``.
    Walking from the anchor detects the first looping component and avoids
    re-expanding it when the path already carries that expansion (#3686).
    """
    abs_path = path.absolute()
    if not abs_path.anchor:
        return resolve_path(path)
    cur = Path(abs_path.anchor)
    parts = abs_path.parts[1:]
    for idx, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            try:
                cur = resolve_path(cur / part)
            except OSError:
                return abs_path
            continue
        candidate = cur / part
        if is_link_loop(candidate):
            try:
                loop_expanded = resolve_path(candidate)
            except OSError:
                return abs_path
            tail = parts[idx + 1 :]
            if not tail:
                return loop_expanded
            if ".." in tail:
                try:
                    return resolve_path(candidate.joinpath(*tail))
                except OSError:
                    return abs_path
            after_loop = candidate.joinpath(*tail)
            folded_after = Path(fold_path_form(str(after_loop)))
            folded_expanded = Path(fold_path_form(str(loop_expanded)))
            if loop_expanded != candidate and (
                folded_after == folded_expanded or folded_after.is_relative_to(folded_expanded)
            ):
                return after_loop
            return loop_expanded.joinpath(*tail)
        try:
            cur = resolve_path(candidate)
        except OSError:
            return abs_path
    return cur


def comparison_path(path: Path | str) -> Path:
    """``path`` resolved once for comparing a source with an exclusion root.

    Matches the key the indexer stores via :func:`norm_path` (resolved once,
    with Unicode normalization form folded on platforms where the filesystem
    folds it), while remaining idempotent across symlink loops whose targets
    add path components (#3686).

    Python 3.12's ``resolve()`` raises ``RuntimeError`` for a symlink loop
    (3.13+ returns a path instead). :func:`resolve_path` returns
    ``os.path.realpath`` there, which keeps the links resolved before the
    loop, so a pinned root whose tier loops still excludes a hit the index
    recorded under it (#3670). An ``OSError`` from resolving leaves the
    spelled absolute path as the key, so the comparison never raises.
    """
    p = Path(path).expanduser()
    try:
        resolved = resolve_path(p)
    except OSError:
        return Path(fold_path_form(str(p.absolute())))
    try:
        os.stat(resolved)
    except OSError as exc:
        if (
            exc.errno == errno.ELOOP
            or getattr(exc, "winerror", None) == WINERROR_CANT_RESOLVE_FILENAME
            or (
                sys.platform == "win32"
                and isinstance(exc, FileNotFoundError)
                and any(is_link_loop(ancestor) for ancestor in resolved.parents)
            )
        ):
            resolved = _resolve_up_to_loop_once(p)
    return Path(fold_path_form(str(resolved)))


def normalize_source_roots(roots: tuple[Path, ...] | None) -> tuple[Path, ...]:
    """Normalize and deduplicate *roots* for path-boundary exclusion checks."""
    if not roots:
        return ()
    return tuple(sorted({comparison_path(root) for root in roots}, key=str))


def source_is_excluded(source_file: Path | str, roots: tuple[Path, ...]) -> bool:
    """Return ``True`` when *source_file* resolves at or under any root in *roots*."""
    if not roots:
        return False
    source = comparison_path(source_file)
    return any(source == root or source.is_relative_to(root) for root in roots)


def join_path_base(base: PurePath, path: PurePath, raw: str) -> PurePath:
    """Start ``path``, which is not absolute, at ``base`` instead of the process cwd.

    For a caller that knows which directory a relative path was written
    against when that is not this process's working directory. Takes pure
    paths so the Windows shapes can be exercised on any platform.

    ``is_absolute()`` is false on Windows for two shapes that are not plainly
    relative. A rooted path with no drive (``\\foo``) joins to the root of
    the base's drive, where a process started in ``base`` would resolve it. A
    drive-relative path (``C:foo``) joins under ``base`` when it names the
    base's drive; on another drive it means that drive's own working
    directory, which only the process that wrote it knows, so it is refused.
    ``raw`` is the text as given, for that message.
    """
    if path.drive and path.drive.casefold() != base.drive.casefold():
        raise ValueError(
            f"{raw!r} is relative to the working directory of drive {path.drive}, which "
            "is not known here; pass an absolute path."
        )
    return base / path


def own_leaf_key(file_path: Path) -> str:
    """The key the store wrote for ``file_path`` while it was a regular file.

    Its resolved parent plus its name as given: the leaf is never followed, so
    a leaf that is, or becomes, a symlink still names its own rows and never
    its target's (#2835, #2878). It does not match another spelling of the
    leaf, so on Windows a name typed in a case other than the stored one names
    no rows.
    """
    return fold_path_form(str(resolve_path(file_path.parent) / file_path.name))


def leaf_names_own_key(own_key: str, resolved: Path) -> bool:
    """Whether ``resolved``, a resolution of a path, is the regular file at ``own_key``.

    Case is compared the way the platform compares it, because Windows'
    ``resolve()`` takes the leaf's on-disk case: a leaf typed ``NOTE.md`` and
    stored as ``note.md`` still names its own key there.
    """
    return os.path.normcase(fold_path_form(str(resolved))) == os.path.normcase(own_key)


def norm_path(p: Path) -> str:
    """Normalize path to a canonical string.

    Resolves symlinks (``/tmp`` → ``/private/tmp`` on macOS) and folds the
    Unicode normalisation form where the filesystem does (macOS), so NFD and
    NFC spellings of the same path compare equal there. Without that,
    non-ASCII paths such as
    ``~/Library/CloudStorage/GoogleDrive-.../내 드라이브/...`` can fail the
    equality check used by the web routes (see issue #235). Elsewhere the two
    forms are two paths and are kept apart — see :func:`fold_path_form`.
    """
    return fold_path_form(resolved_spelling(p))


def resolved_spelling(p: Path) -> str:
    """Resolve a path with norm_path's fallback, keeping its filesystem spelling."""
    try:
        return str(resolve_path(p))
    except OSError:
        return str(p)


def fts_source_text(stored_source: str) -> str:
    """The text ``chunks_fts.source_file`` holds for a chunk stored at *stored_source*.

    That column exists so a query naming a file still finds the file once no
    chunk's content matches (#2224). Only the file's name serves that. Every
    other word of the path is shared: a directory's words appear in every
    chunk under it, and an extension in every file of its type. As terms they
    made a query naming the memory dir's root, or ``md``, return every chunk
    under it (#3208). So the column holds the last path component with its
    last suffix removed: ``/home/me/notes/octopus.md`` is ``octopus``.

    Both separators split, whatever the host, so a database gives the same
    terms on every OS, including a Windows-made store opened on POSIX. Only
    the last suffix goes (``archive.tar.md`` is ``archive.tar``), and a
    leading dot is not a suffix (``.bashrc`` stays). The function is not
    idempotent on multi-dot names, so derive it from ``chunks.source_file``,
    never from a value already in ``chunks_fts``.
    """
    name = stored_source.replace("\\", "/").rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return name[:dot] if dot > 0 else name


def canonical_caseless_path(text: str) -> str:
    """Return *text* in Unicode D145 canonical caseless form (NFC/NFD-invariant)."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def cited_source_stem_key(stored_or_cited_path: str) -> str:
    """Normalized, casefolded trailing filename stem for indexed cited-path lookup.

    Extracts the trailing whitespace-delimited filename word (without leading
    ``@`` or final extension) and applies Unicode D145 canonical caseless
    folding so ``Straße.py`` <-> ``STRASSE.py``, ``café.py`` <-> ``cafe\\u0301.py``,
    and spaced leaves like ``My Notes/Update plan.md`` share one B-tree key
    without scanning non-ASCII parent directories.
    """
    leaf = stored_or_cited_path.replace("\\", "/").strip("/").rsplit("/", 1)[-1]
    words = [w for w in leaf.split(" ") if w]
    tail = (words[-1] if words else leaf).lstrip("@")
    dot = tail.rfind(".")
    stem = tail[:dot] if dot > 0 else tail
    return canonical_caseless_path(stem)


def stored_key_moved(key: str) -> bool:
    """True when the stored source key ``key`` no longer resolves to itself.

    Keys are :func:`norm_path` forms when written, so this means a component
    became a symlink since, or the key predates a normalization change (a
    ``/tmp`` alias). Either way the file at the key is not the one indexed
    under it, and anything that would act on the filesystem through the key
    reaches another path (#2835). Unicode form alone is not a move: the
    comparison folds ``key`` the way :func:`norm_path` folds its result.
    Resolves, so async callers run it in a thread.
    """
    return norm_path(Path(key)) != fold_path_form(key)


def _caseless(key: str) -> str:
    """``key`` in Unicode canonical caseless form (D145), separators as ``/`` on Windows.

    Broader than any filesystem's own folding on purpose: it only picks the
    keys :func:`source_twins` then checks on disk, so a false match costs two
    ``lstat`` calls and nothing else.
    """
    if os.name == "nt":
        key = key.replace("\\", "/")
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", key).casefold())


def _uppercased(key: str) -> str:
    """``key`` upper-cased, the way NTFS compares names (its upcase table).

    Case folding and upper-casing disagree on some letters: dotless ``ı``
    upper-cases to ``I`` but folds to itself, so the two spellings match here
    and not in :func:`_caseless`.
    """
    if os.name == "nt":
        key = key.replace("\\", "/")
    return unicodedata.normalize("NFD", key).upper()


def twin_candidates(key: str, stored: Iterable[str]) -> list[str]:
    """The stored keys other than ``key`` that may name its file under another spelling.

    A string comparison only, no filesystem access: keys equal to ``key`` in
    canonical caseless form or upper-cased. Sorted, so a caller naming one of
    them names the same one every time.
    """
    folded, upper = _caseless(key), _uppercased(key)
    return sorted(
        {k for k in stored if k != key and (_caseless(k) == folded or _uppercased(k) == upper)}
    )


def is_root_candidate(target: str | Path, root: str | Path) -> bool:
    """Whether *target* may lie under *root* by textual component comparison (#4312).

    A string comparison only, no filesystem access: compares each component up
    to *root*'s depth using :func:`_caseless` and :func:`_uppercased`. Callers
    such as deferred-edit replay use this to admit candidate rows without
    stat'ing detached mounts, leaving real identity verification to the
    subsequent index pass.
    """
    root_parts = Path(root).parts
    target_parts = Path(target).parts
    if not root_parts or len(target_parts) <= len(root_parts):
        return False
    for left, right in zip(root_parts, target_parts):
        if (
            left != right
            and _caseless(left) != _caseless(right)
            and _uppercased(left) != _uppercased(right)
        ):
            return False
    return True


def _source_identity(key: str) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the entry at ``key``, not following a leaf symlink.

    ``None`` when there is no entry, or the filesystem reports no inode
    (``st_ino == 0``), which is no identity rather than a shared one.
    """
    try:
        info = os.lstat(key)
    except (OSError, ValueError):
        return None
    return None if info.st_ino == 0 else (info.st_dev, info.st_ino)


def source_twins(key: str, stored: Iterable[str]) -> list[str]:
    """The stored keys that name the same file as ``key`` under another spelling (#3408).

    On a case-insensitive volume ``Notes/a.md`` and ``notes/a.md`` are one
    file, and indexing both spellings stores its lines twice. A twin is a
    :func:`twin_candidates` key whose entry has ``key``'s device and inode.
    ``lstat``, so a key whose leaf has become a symlink to the file is a link,
    not the file (#2835). No identity on either side, no twin. On a
    case-sensitive volume two case spellings are two inodes, so nothing there
    is a twin; a hard link under a caseless-equal name is, and rewrites through
    it are then refused for the same reason. Stats files, so async callers run
    it in a thread.
    """
    candidates = twin_candidates(key, stored)
    if not candidates:
        return []
    own = _source_identity(key)
    if own is None:
        return []
    return [k for k in candidates if _source_identity(k) == own]


def stored_key_spellings(spelling: str) -> list[str]:
    """The stored-key spellings a caller's path string may stand for, in order.

    No filesystem access: ``spelling`` normalized by ``Path`` alone (native
    separators, ``.`` and repeated separators), and on macOS also with the
    ``/private`` prefix that ``server.formatters._display_path`` strips from a
    ``/tmp`` path, so a path copied from ``mem_list`` finds its key.
    """
    lexical = str(Path(spelling))
    spellings = [lexical]
    if sys.platform == "darwin" and lexical.startswith("/tmp/"):  # nosec B108
        spellings.append("/private" + lexical)
    return spellings


def stored_key_for(spelling: str, stored: Iterable[Path | str]) -> Path | None:
    """The stored source key ``spelling`` names, matched as a string only (#2835).

    A key equal to one of :func:`stored_key_spellings` matches; failing that,
    the one key whose folded Unicode form equals theirs, a key written before
    keys were folded (#235). Two keys folding alike match neither. Nothing is
    resolved: a delete by the path a caller typed must not follow a file that
    has become a symlink to another source's rows, and every way of matching
    other spellings (case, a directory alias, a link) found another path that
    did. A caller gets ``None`` for those and refuses.
    """
    keys = {str(p) for p in stored}
    candidates = stored_key_spellings(spelling)
    for candidate in candidates:
        if candidate in keys:
            return Path(candidate)
    forms = {fold_path_form(candidate) for candidate in candidates}
    hits = {key for key in keys if fold_path_form(key) in forms}
    return Path(hits.pop()) if len(hits) == 1 else None


def norm_dir_prefix(d: str | Path) -> str:
    """Return the directory path normalized for ``str.startswith`` matching.

    Adds a trailing ``os.sep`` (platform-native separator) so a configured
    dir does not falsely claim files under a sibling sharing the same
    prefix (e.g. ``/foo`` should not match ``/foo-bar/...``). Always runs
    through :func:`norm_path` (which resolves symlinks and folds the
    Unicode form where the filesystem does) so the prefix shape matches the
    source-side normalisation regardless of whether the dir currently exists
    on disk — the chunks
    table holds resolved paths, and a configured-but-missing dir would
    otherwise compare in raw ``/tmp`` form against resolved
    ``/private/tmp`` source paths on macOS.

    The trailing-separator step uses ``os.sep`` rather than a hardcoded
    ``"/"`` so the prefix is consistent with ``norm_path``'s output on
    Windows, where ``Path.resolve()`` returns backslash-separated strings
    (``C:\\Users\\foo``) — a hardcoded ``"/"`` would yield a mixed-form
    prefix that never matches a native source path under
    ``startswith`` (#647). On POSIX, ``os.sep == "/"`` so behaviour is
    unchanged.

    Used by :func:`memory_dir_stats` (which buckets chunks per configured
    dir), :func:`resolve_owning_memory_dir` (which goes the other way —
    given a source, find the owning dir) and the read-only-root predicate
    on both the config and the engine. Keeping the normalisation in one
    place ensures those views stay consistent when the prefix rules
    evolve. Lives here rather than in ``indexing.engine`` because
    ``config`` validates read-only roots with it and must not import the
    engine; ``indexing.engine`` re-exports the name for its own callers.
    """
    p = Path(d).expanduser()
    base = norm_path(p)
    if not base.endswith(os.sep):
        base += os.sep
    return base


def _path_parts(spelling: str) -> tuple[str, ...]:
    return Path(spelling).parts


class RootMatchCache:
    """Share directory lookups within a single listing, disk walk or remove sweep."""

    def __init__(self) -> None:
        self.root_parts = cache(_path_parts)
        # One source is compared with many roots before the caller advances.
        self.target_parts = lru_cache(maxsize=1)(_path_parts)
        # A string key keeps WindowsPath equality from conflating two spellings.
        self.identity = cache(_source_identity)


def root_relative_path(
    target: str,
    root: str,
    *,
    memo: RootMatchCache | None = None,
    allow_unknown: bool = False,
) -> str | None:
    """Return the suffix of a normalized path under a root, or '' for the root itself.

    Keep the target's spelling, including for stored keys whose leaf may now
    be missing or relinked. A caseless prefix only identifies a candidate.
    Each differently spelled directory component must name the same entry on
    disk. Using lstat prevents a new symlink at an old spelling from claiming
    another root's rows. Equal components need no lookup, so a missing child
    can still be attributed to its existing parent. A surviving root in a remove
    sweep uses ``allow_unknown`` to keep a row when identity is unavailable.
    A verified mismatch in any component still rules out that root.
    """
    prefix = root if root.endswith(os.sep) else root + os.sep
    if target.startswith(prefix):
        return target[len(prefix) :]
    directory = target + os.sep
    if directory == prefix:
        return ""
    if (
        directory.isascii()
        and prefix.isascii()
        and not directory.lower().startswith(prefix.lower())
    ):
        return None

    root_parts = memo.root_parts(root) if memo else _path_parts(root)
    target_parts = memo.target_parts(target) if memo else _path_parts(target)
    if not root_parts or len(target_parts) < len(root_parts):
        return None
    differences = []
    for depth, (left, right) in enumerate(zip(root_parts, target_parts), 1):
        if left != right:
            if _caseless(left) != _caseless(right) and _uppercased(left) != _uppercased(right):
                return None
            differences.append(depth)

    # Reject unrelated roots above before touching the filesystem at a shared
    # ancestor such as Users/users.
    identity = memo.identity if memo else _source_identity
    for depth in differences:
        root_id = identity(str(Path(*root_parts[:depth])))
        target_id = identity(str(Path(*target_parts[:depth])))
        if root_id is None or target_id is None:
            if not allow_unknown:
                return None
        elif root_id != target_id:
            return None
    return os.sep.join(target_parts[len(root_parts) :])


def _identity_match(
    spellings: tuple[str, ...], root_norm: str, *, known_identity: bool = False
) -> bool:
    """Whether either spelling passes through ``root`` itself, by inode identity.

    This replaces asking whether the filesystem folds case. That question had no
    trustworthy answer — a probe either inspected entries another tool owns, or
    created one inside a directory memtomem promised not to write into — and one
    answer was then applied to a whole path whose components can sit on
    different filesystems.

    Identity needs none of that. ``norm_path`` has already resolved the
    spelling, so slicing it to the root's own depth names the directory that
    occupies the root's position in that path, whatever case it was typed in and
    whatever links were traversed to get there. ``(st_dev, st_ino)`` then says
    whether that is the protected directory. A case-insensitive filesystem
    answers yes for ``VAULT`` because it really is the same directory; a
    case-sensitive one answers no because it really is not. Nothing is written,
    nothing is cached, and no property is extrapolated across a mount boundary.

    ``stat`` follows links deliberately. A path that reaches the protected
    directory reaches it however it is spelled; the one over-refusal this adds
    is a link *outside* the root pointing at it, where replacing the link would
    not touch the root. For a protection rule that is the safe direction.

    The root must exist to have an identity. When it does not, only the literal
    prefix rule applies — see :func:`is_under_any_root`.

    ``root_norm`` is the **already normalized** root — the same string the
    literal prefix was built from, minus its trailing separator. Re-deriving it
    here is what broke this once: ``norm_dir_prefix`` expands ``~`` and this did
    not, so a ``~/Vault`` root had its prefix built from the home directory
    while the identity arm stat'ed ``<cwd>/~/Vault`` and matched nothing. Two
    arms of one rule must be told which path they are about, not each work it
    out.
    """
    root_path = Path(root_norm)
    try:
        root_stat = root_path.stat()
    except OSError:
        return False
    # ``st_ino == 0`` is a filesystem that does not answer identity (some FUSE
    # and SMB mounts): every directory on it then has the root's key. A caller
    # that refuses on a match can live with that. One that permits on a match
    # passes ``known_identity`` and gets the literal prefix rule alone there.
    if known_identity and root_stat.st_ino == 0:
        return False
    key = (root_stat.st_dev, root_stat.st_ino)
    depth = len(root_path.parts)
    for spelling in spellings:
        parts = Path(spelling).parts
        if len(parts) < depth:
            continue
        try:
            at_depth = Path(*parts[:depth]).stat()
        except OSError:
            continue
        if (at_depth.st_dev, at_depth.st_ino) == key:
            return True
    return False


def is_under_any_root(
    target: str | Path, roots: Iterable[str | Path], *, resolved: bool = False
) -> bool:
    """Whether ``target`` lies under any directory in ``roots``.

    The single containment rule for read-only index roots. It lives beside
    :func:`norm_dir_prefix` rather than on ``IndexEngine`` because three
    callers need it and only one of them has an engine: the engine's
    ``is_read_only_source``, ``mm memory doctor --fix`` (which refuses to
    rewrite a protected provider index), and ``PinnedContextStore``'s
    mutating methods. Each hand-rolling the same ``norm_path`` /
    ``norm_dir_prefix`` pair is how the three would drift apart, and a
    protection rule that means something slightly different at each surface
    is the bug this feature exists to avoid.

    Two spellings of the path are checked, because a symlink puts the file and
    its directory entry in different places and different operations act on
    different ones:

    * **Fully resolved.** Right for a path whose *parent* is a symlink into a
      protected root — ``/writable/link/note.md`` pointing into ``/vault`` is
      under ``/vault`` even though neither configured root contains the other,
      and an ``open()`` write follows the link to the protected bytes.
    * **Entry location** — parent resolved, leaf name left literal. Right for
      the mirror case: a link that *lives* inside a protected root and points
      out. ``os.replace`` and ``unlink`` act on that directory entry, so they
      would replace or remove something inside the vault while the resolved
      path says the file is elsewhere. This is the same reasoning
      ``refuse_replace_target``'s symlink arm carries, applied to the callers
      that do not go through it.

    Either one matching refuses. For an ordinary path the two spellings are
    identical, so this adds no refusals that were not already there — only the
    symlink cases differ, and for those the safe answer is the protected one.

    The root **itself** counts as under itself. ``norm_dir_prefix`` ends in a
    separator so it cannot match the bare root path, and callers do ask about
    the directory (the upload route checks its whole destination before
    creating anything inside it) — without this, protecting exactly that
    directory protected everything in it except the act of preparing it.

    A spelling that matches neither prefix literally can still *be* the root —
    ``VAULT/note.md`` for ``/Vault`` on a case-insensitive volume names the
    protected file. That is settled by :func:`_identity_match`, which asks the
    kernel whether the directory at the root's depth is the root, rather than
    asking the filesystem whether it folds case and applying that answer to the
    whole path. On a case-sensitive volume ``/vault`` and ``/Vault`` are two
    directories with two inodes, so nothing is refused that nobody protected.

    **A root that does not exist yet has no identity**, so only the literal
    prefix rule covers it: a differently cased spelling of an uncreated root is
    not refused. The same spelling still is. This is narrower than the probe
    this replaced, which guessed the answer from a neighbouring directory --
    and guessed it by writing into one.

    ``resolved=True`` says ``target`` already is one resolution of the path,
    taken by the caller when it read the file, and it is matched as given: one
    spelling, no second resolution of the full path, so a path changed since
    that resolution is not followed (#3306). The roots are matched as above,
    and the identity check still looks up the target's spelling cut at a root's
    depth.
    """
    if not roots:
        return False
    if resolved:
        given = (fold_path_form(str(target)),)
        return any(_spellings_under_root(given, root) for root in roots)
    path = Path(target).expanduser()
    full = norm_path(path)
    # ``norm_path`` would resolve the leaf too, which is exactly what this
    # second spelling must not do.
    entry = norm_path(path.parent).rstrip(os.sep) + os.sep + path.name
    # For a path with no symlink in it the two spellings are identical, which is
    # the common case; checking it twice doubles the stat calls per root.
    spellings = (full,) if entry == full else (full, entry)
    return any(_spellings_under_root(spellings, root) for root in roots)


def _spellings_under_root(
    spellings: tuple[str, ...], root: str | Path, *, known_identity: bool = False
) -> bool:
    """Whether any normalized spelling is ``root`` or lies under it.

    ``known_identity`` is for :func:`_identity_match`.
    """
    prefix = norm_dir_prefix(root)
    bare = prefix.rstrip(os.sep)
    if any(s == bare or s.startswith(prefix) for s in spellings):
        return True
    return _identity_match(spellings, bare, known_identity=known_identity)


def resolves_under_any_root(target: str | Path, roots: Iterable[str | Path]) -> bool:
    """Whether the file ``target`` resolves to lies under any directory in ``roots``.

    The allowing twin of :func:`is_under_any_root`, for a rule that permits a
    write where that one refuses it. A refusal can afford to match on either
    spelling of a path through a symlink. A permission cannot: a write opened
    through ``target`` lands where it resolves, so only the fully resolved
    spelling counts, and a link inside a root that points out of it is not
    under the root. Each root is matched as in :func:`is_under_any_root`,
    except that a directory is taken for the root by identity only where the
    filesystem reports one (see :func:`_identity_match`).

    A path whose resolution raises ``OSError`` is under nothing; ``norm_path``
    would fall back to the spelling as typed, which is a path nobody resolved.
    A symlink loop does not raise: :func:`resolve_path` returns the path up to
    the loop, which cannot be opened, and that path is matched like any other.
    """
    try:
        resolved = fold_path_form(str(resolve_path(Path(target).expanduser())))
    except OSError:
        return False
    return any(_spellings_under_root((resolved,), root, known_identity=True) for root in roots)


def roots_overlap(one: str | Path, other: str | Path) -> bool:
    """Whether one of two configured directories is, or contains, the other.

    True for every pair ``IndexingConfig.check_read_only_roots_disjoint``
    refuses: the second comparison is the one that check makes.
    :func:`resolves_under_any_root` alone would miss a path that cannot be
    resolved, and a directory that does not exist yet whose existing parent is
    spelled in another case (#2499).
    """
    if resolves_under_any_root(one, [other]) or resolves_under_any_root(other, [one]):
        return True
    a, b = norm_dir_prefix(one), norm_dir_prefix(other)
    return root_relative_path(a, b) is not None or root_relative_path(b, a) is not None


def project_boundary_key(project_context_root: Path | str | None) -> str:
    """Return the non-reversible key used to isolate project-owned records.

    ``None`` is a real boundary: it represents a user-only invocation outside
    a registered project.  Absolute roots are never persisted in history rows
    or returned through diagnostics.

    The root is folded to NFC on every platform, unlike :func:`norm_path`.
    This key is a hash that history, search runs and feedback are stored
    under; it is never used to open a path, so folding it cannot point
    anything at a missing file (#2544). Following ``norm_path``'s per-platform
    rule instead would give an NFD root on Linux or Windows a new key and hide
    every row already written under the old one. The cost is that two roots
    differing only in Unicode form share one boundary there, as they always
    have.
    """
    if project_context_root is None:
        return "user"
    canonical = unicodedata.normalize("NFC", norm_path(Path(project_context_root)))
    return hashlib.sha256(f"project\0{canonical}".encode("utf-8")).hexdigest()


def match_source_filter_value(filter_str: str, source_path: str) -> bool:
    """Canonical substring-or-glob source matcher, separator portable."""
    norm_filter = filter_str.replace("\\", "/")
    norm_source = source_path.replace("\\", "/")
    if any(char in norm_filter for char in ("*", "?", "[")):
        return fnmatch(norm_source, norm_filter)
    return norm_filter in norm_source


# Known file extensions eligible for unquoted natural-language path citations in
# BM25 queries: the exact union of ``tools.code_refs._FILE_EXTENSIONS`` and
# ``chunking.code_languages.ALL_CODE_EXTENSIONS`` (pinned by
# ``test_code_path_and_subtoken_search.py`` so storage stays decoupled from
# ``tools`` and ``chunking`` without vocabulary drift). Extensionless words and
# dotted identifiers like ``app.config``, ``0.8.0``, or ``ChunkerRegistry.get``
# are never parsed as file citations.
QUERY_CITATION_EXTENSIONS: frozenset[str] = frozenset(
    "astro bash bat c cc cfg cjs clj cmake conf cpp cs css csv cts cxx dart ex exs fish go "
    "gql gradle graphql h hcl hh hpp hs htm html hxx ini ipynb java jl js json jsonc jsx kt "
    "kts less lock lua m md mdx mjs ml mm mts nix php pl proto ps1 py pyi r rb rs rst sass "
    "scala scss sh sql svelte svg swift tf toml ts tsx txt vue xml yaml yml zig zsh".split()
)


# Precomputed Unicode 15.1.0 General_Category ``M*`` (Mn, Mc, Me) combining-mark
# character-class ranges so Python 3.12 / 3.13 imports never scan ``range(0x110000)``,
# paired with a cached runtime fallback whenever ``unicodedata.unidata_version``
# differs (e.g. Python 3.14+ / Unicode 16.0+) so regex parsing and runtime
# ``unicodedata.category(ch).startswith("M")`` boundary checks always agree.
# Reproducible generation command:
#   uv run python -c "from memtomem.storage.sqlite_helpers import _generate_unicode_combining_mark_ranges; print(ascii(_generate_unicode_combining_mark_ranges()))"
_UNICODE_COMBINING_MARKS_VERSION = "15.1.0"
_UNICODE_15_1_COMBINING_MARKS = (
    "\u0300-\u036f\u0483-\u0489\u0591-\u05bd\u05bf\u05c1-\u05c2\u05c4-\u05c5\u05c7"
    "\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06dc\u06df-\u06e4\u06e7-\u06e8\u06ea-\u06ed"
    "\u0711\u0730-\u074a\u07a6-\u07b0\u07eb-\u07f3\u07fd\u0816-\u0819\u081b-\u0823"
    "\u0825-\u0827\u0829-\u082d\u0859-\u085b\u0898-\u089f\u08ca-\u08e1\u08e3-\u0903"
    "\u093a-\u093c\u093e-\u094f\u0951-\u0957\u0962-\u0963\u0981-\u0983\u09bc\u09be-\u09c4"
    "\u09c7-\u09c8\u09cb-\u09cd\u09d7\u09e2-\u09e3\u09fe\u0a01-\u0a03\u0a3c\u0a3e-\u0a42"
    "\u0a47-\u0a48\u0a4b-\u0a4d\u0a51\u0a70-\u0a71\u0a75\u0a81-\u0a83\u0abc\u0abe-\u0ac5"
    "\u0ac7-\u0ac9\u0acb-\u0acd\u0ae2-\u0ae3\u0afa-\u0aff\u0b01-\u0b03\u0b3c\u0b3e-\u0b44"
    "\u0b47-\u0b48\u0b4b-\u0b4d\u0b55-\u0b57\u0b62-\u0b63\u0b82\u0bbe-\u0bc2\u0bc6-\u0bc8"
    "\u0bca-\u0bcd\u0bd7\u0c00-\u0c04\u0c3c\u0c3e-\u0c44\u0c46-\u0c48\u0c4a-\u0c4d"
    "\u0c55-\u0c56\u0c62-\u0c63\u0c81-\u0c83\u0cbc\u0cbe-\u0cc4\u0cc6-\u0cc8\u0cca-\u0ccd"
    "\u0cd5-\u0cd6\u0ce2-\u0ce3\u0cf3\u0d00-\u0d03\u0d3b-\u0d3c\u0d3e-\u0d44\u0d46-\u0d48"
    "\u0d4a-\u0d4d\u0d57\u0d62-\u0d63\u0d81-\u0d83\u0dca\u0dcf-\u0dd4\u0dd6\u0dd8-\u0ddf"
    "\u0df2-\u0df3\u0e31\u0e34-\u0e3a\u0e47-\u0e4e\u0eb1\u0eb4-\u0ebc\u0ec8-\u0ece"
    "\u0f18-\u0f19\u0f35\u0f37\u0f39\u0f3e-\u0f3f\u0f71-\u0f84\u0f86-\u0f87\u0f8d-\u0f97"
    "\u0f99-\u0fbc\u0fc6\u102b-\u103e\u1056-\u1059\u105e-\u1060\u1062-\u1064\u1067-\u106d"
    "\u1071-\u1074\u1082-\u108d\u108f\u109a-\u109d\u135d-\u135f\u1712-\u1715\u1732-\u1734"
    "\u1752-\u1753\u1772-\u1773\u17b4-\u17d3\u17dd\u180b-\u180d\u180f\u1885-\u1886\u18a9"
    "\u1920-\u192b\u1930-\u193b\u1a17-\u1a1b\u1a55-\u1a5e\u1a60-\u1a7c\u1a7f\u1ab0-\u1ace"
    "\u1b00-\u1b04\u1b34-\u1b44\u1b6b-\u1b73\u1b80-\u1b82\u1ba1-\u1bad\u1be6-\u1bf3"
    "\u1c24-\u1c37\u1cd0-\u1cd2\u1cd4-\u1ce8\u1ced\u1cf4\u1cf7-\u1cf9\u1dc0-\u1dff"
    "\u20d0-\u20f0\u2cef-\u2cf1\u2d7f\u2de0-\u2dff\u302a-\u302f\u3099-\u309a\ua66f-\ua672"
    "\ua674-\ua67d\ua69e-\ua69f\ua6f0-\ua6f1\ua802\ua806\ua80b\ua823-\ua827\ua82c"
    "\ua880-\ua881\ua8b4-\ua8c5\ua8e0-\ua8f1\ua8ff\ua926-\ua92d\ua947-\ua953\ua980-\ua983"
    "\ua9b3-\ua9c0\ua9e5\uaa29-\uaa36\uaa43\uaa4c-\uaa4d\uaa7b-\uaa7d\uaab0\uaab2-\uaab4"
    "\uaab7-\uaab8\uaabe-\uaabf\uaac1\uaaeb-\uaaef\uaaf5-\uaaf6\uabe3-\uabea\uabec-\uabed"
    "\ufb1e\ufe00-\ufe0f\ufe20-\ufe2f\U000101fd\U000102e0\U00010376-\U0001037a"
    "\U00010a01-\U00010a03\U00010a05-\U00010a06\U00010a0c-\U00010a0f\U00010a38-\U00010a3a"
    "\U00010a3f\U00010ae5-\U00010ae6\U00010d24-\U00010d27\U00010eab-\U00010eac"
    "\U00010efd-\U00010eff\U00010f46-\U00010f50\U00010f82-\U00010f85\U00011000-\U00011002"
    "\U00011038-\U00011046\U00011070\U00011073-\U00011074\U0001107f-\U00011082"
    "\U000110b0-\U000110ba\U000110c2\U00011100-\U00011102\U00011127-\U00011134"
    "\U00011145-\U00011146\U00011173\U00011180-\U00011182\U000111b3-\U000111c0"
    "\U000111c9-\U000111cc\U000111ce-\U000111cf\U0001122c-\U00011237\U0001123e\U00011241"
    "\U000112df-\U000112ea\U00011300-\U00011303\U0001133b-\U0001133c\U0001133e-\U00011344"
    "\U00011347-\U00011348\U0001134b-\U0001134d\U00011357\U00011362-\U00011363"
    "\U00011366-\U0001136c\U00011370-\U00011374\U00011435-\U00011446\U0001145e"
    "\U000114b0-\U000114c3\U000115af-\U000115b5\U000115b8-\U000115c0\U000115dc-\U000115dd"
    "\U00011630-\U00011640\U000116ab-\U000116b7\U0001171d-\U0001172b\U0001182c-\U0001183a"
    "\U00011930-\U00011935\U00011937-\U00011938\U0001193b-\U0001193e\U00011940"
    "\U00011942-\U00011943\U000119d1-\U000119d7\U000119da-\U000119e0\U000119e4"
    "\U00011a01-\U00011a0a\U00011a33-\U00011a39\U00011a3b-\U00011a3e\U00011a47"
    "\U00011a51-\U00011a5b\U00011a8a-\U00011a99\U00011c2f-\U00011c36\U00011c38-\U00011c3f"
    "\U00011c92-\U00011ca7\U00011ca9-\U00011cb6\U00011d31-\U00011d36\U00011d3a"
    "\U00011d3c-\U00011d3d\U00011d3f-\U00011d45\U00011d47\U00011d8a-\U00011d8e"
    "\U00011d90-\U00011d91\U00011d93-\U00011d97\U00011ef3-\U00011ef6\U00011f00-\U00011f01"
    "\U00011f03\U00011f34-\U00011f3a\U00011f3e-\U00011f42\U00013440\U00013447-\U00013455"
    "\U00016af0-\U00016af4\U00016b30-\U00016b36\U00016f4f\U00016f51-\U00016f87"
    "\U00016f8f-\U00016f92\U00016fe4\U00016ff0-\U00016ff1\U0001bc9d-\U0001bc9e"
    "\U0001cf00-\U0001cf2d\U0001cf30-\U0001cf46\U0001d165-\U0001d169\U0001d16d-\U0001d172"
    "\U0001d17b-\U0001d182\U0001d185-\U0001d18b\U0001d1aa-\U0001d1ad\U0001d242-\U0001d244"
    "\U0001da00-\U0001da36\U0001da3b-\U0001da6c\U0001da75\U0001da84\U0001da9b-\U0001da9f"
    "\U0001daa1-\U0001daaf\U0001e000-\U0001e006\U0001e008-\U0001e018\U0001e01b-\U0001e021"
    "\U0001e023-\U0001e024\U0001e026-\U0001e02a\U0001e08f\U0001e130-\U0001e136\U0001e2ae"
    "\U0001e2ec-\U0001e2ef\U0001e4ec-\U0001e4ef\U0001e8d0-\U0001e8d6\U0001e944-\U0001e94a"
    "\U000e0100-\U000e01ef"
)
_UNICODE_COMBINING_MARKS_BY_VERSION: dict[str, str] = {
    _UNICODE_COMBINING_MARKS_VERSION: _UNICODE_15_1_COMBINING_MARKS,
}


def _generate_unicode_combining_mark_ranges() -> str:
    """Build the ``_UNICODE_COMBINING_MARKS`` range string from ``unicodedata``."""
    category = unicodedata.category
    cps = [cp for cp in range(0x110000) if category(chr(cp)).startswith("M")]
    ranges: list[str] = []
    start = end = cps[0]
    for cp in cps[1:]:
        if cp == end + 1:
            end = cp
        else:
            ranges.append(f"{chr(start)}-{chr(end)}" if start < end else chr(start))
            start = end = cp
    ranges.append(f"{chr(start)}-{chr(end)}" if start < end else chr(start))
    return "".join(ranges)


@lru_cache(maxsize=4)
def _resolve_unicode_combining_marks(version: str) -> str:
    """Return combining-mark character-class ranges matching *version*."""
    precomputed = _UNICODE_COMBINING_MARKS_BY_VERSION.get(version)
    if precomputed is not None:
        return precomputed
    return _generate_unicode_combining_mark_ranges()


def _compile_citation_regexes(
    combining_marks: str,
) -> tuple[
    str,
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
    re.Pattern[str],
]:
    """Compile citation-parsing regexes parameterized by *combining_marks*."""
    w_mark = rf"\w{combining_marks}"
    w_mark_word_re = re.compile(rf"[{w_mark}]+")
    citation_segment = rf"(?:[{w_mark}.@+-]{{1,255}}|\[{{1,2}}[{w_mark}.-]{{1,255}}\]{{1,2}}|\([{w_mark}.-]{{1,255}}\))"
    citation_leaf = rf"(?:[{w_mark}.+-]{{1,255}}?|\[{{1,2}}[{w_mark}.-]{{1,255}}\]{{1,2}}|\([{w_mark}.-]{{1,255}}\))"
    citation_re = re.compile(
        rf"""
        (?<![{w_mark}/\\.:@~$}}%>*+-])
        @?(?P<path>(?:~[/\\]|\\\\|[A-Za-z]:[/\\]|/)?(?:{citation_segment}[/\\]){{0,64}}{citation_leaf}\.(?P<ext>[A-Za-z][A-Za-z0-9]{{0,9}}))
        (?![A-Za-z0-9_/\\{combining_marks}-]|\.[A-Za-z0-9])
        (?:
            ::(?P<symbol>[A-Za-z_][A-Za-z0-9_]*(?:(?:::|\.)[A-Za-z_][A-Za-z0-9_]*)*)
          | :(?P<line>[1-9]\d{{0,6}})(?:-(?P<end>[1-9]\d{{0,6}})|:(?P<col>[1-9]\d{{0,4}}))?(?!\d)
          | \#L(?P<hline>[1-9]\d{{0,6}})(?:-L?(?P<hend>[1-9]\d{{0,6}}))?(?!\d)
        )?
        """,
        re.VERBOSE,
    )
    md_emph_re = re.compile(rf"(?<![{w_mark}/\\*])(\*{{1,2}})([^\s*]+)\1(?![{w_mark}*])")
    file_prefix_re = re.compile(rf"(?i)(?<![{w_mark}/\\.:@~$}}%>*+-])file:(?=[{w_mark}@~./\\])")
    ko_postposition_re = re.compile(
        r"(?:으로부터|로부터|에게서|한테서|에서는|에서도|에서만|에서의|으로는|으로도|으로만|으로의"
        r"|까지는|까지도|까지만|부터는|부터도|에는|에도|에만|로는|로도|로만|로의"
        r"|에서|에게|한테|으로|부터|까지|처럼|보다|마다|조차|마저|이나|이란|이며|이랑|하고"
        r"|을|를|이|가|은|는|에|의|와|과|로|도|만|랑|나|란|며|께)"
        rf"(?![{w_mark}\u1100-\u11ff\u3130-\u318f])"
    )
    right_path_tail_re = re.compile(rf"[A-Za-z0-9_/\\{combining_marks}-]|\.[A-Za-z0-9]")
    return (
        w_mark,
        w_mark_word_re,
        citation_re,
        md_emph_re,
        file_prefix_re,
        ko_postposition_re,
        right_path_tail_re,
    )


_QUERY_URL_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s<>\"'`]+")

if TYPE_CHECKING:
    _UNICODE_COMBINING_MARKS: str
    _W_MARK: str
    _W_MARK_WORD_RE: re.Pattern[str]
    _QUERY_CITATION_RE: re.Pattern[str]
    _QUERY_MD_EMPH_RE: re.Pattern[str]
    _QUERY_FILE_PREFIX_RE: re.Pattern[str]
    _QUERY_KO_POSTPOSITION_RE: re.Pattern[str]
    _QUERY_RIGHT_PATH_TAIL_RE: re.Pattern[str]

_LAZY_CITATION_GLOBALS: frozenset[str] = frozenset(
    {
        "_UNICODE_COMBINING_MARKS",
        "_W_MARK",
        "_W_MARK_WORD_RE",
        "_QUERY_CITATION_RE",
        "_QUERY_MD_EMPH_RE",
        "_QUERY_FILE_PREFIX_RE",
        "_QUERY_KO_POSTPOSITION_RE",
        "_QUERY_RIGHT_PATH_TAIL_RE",
    }
)
_citation_regexes_ready = False
for _lazy_attr in _LAZY_CITATION_GLOBALS:
    globals().pop(_lazy_attr, None)


def _ensure_citation_regexes() -> None:
    """Lazily initialize version-matched combining marks and citation regexes on first use."""
    global _citation_regexes_ready
    global _UNICODE_COMBINING_MARKS, _W_MARK, _W_MARK_WORD_RE
    global _QUERY_CITATION_RE, _QUERY_MD_EMPH_RE, _QUERY_FILE_PREFIX_RE
    global _QUERY_KO_POSTPOSITION_RE, _QUERY_RIGHT_PATH_TAIL_RE
    if _citation_regexes_ready:
        return
    marks = _resolve_unicode_combining_marks(unicodedata.unidata_version)
    (
        _W_MARK,
        _W_MARK_WORD_RE,
        _QUERY_CITATION_RE,
        _QUERY_MD_EMPH_RE,
        _QUERY_FILE_PREFIX_RE,
        _QUERY_KO_POSTPOSITION_RE,
        _QUERY_RIGHT_PATH_TAIL_RE,
    ) = _compile_citation_regexes(marks)
    _UNICODE_COMBINING_MARKS = marks
    _citation_regexes_ready = True


def __getattr__(name: str) -> Any:
    if name in _LAZY_CITATION_GLOBALS:
        _ensure_citation_regexes()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Upper bounds on distinct cited file paths and distinct line/symbol pins
# resolved per BM25 query so a pasted multi-frame stack trace or repeated
# single-file pin list stays bounded while still stripping all citations from
# ``remaining_query``.
MAX_QUERY_CITED_PATHS = 16
MAX_QUERY_CITED_PINS = 16
MAX_QUERY_CITED_OCCURRENCES = 32
_SPACED_TAIL_DEPTHS = (1, 2, 3, 4)

_QUERY_COORD_TAIL_RE = re.compile(
    r"""
    (?:
        ::(?P<symbol>[A-Za-z_][A-Za-z0-9_]*(?:(?:::|\.)[A-Za-z_][A-Za-z0-9_]*)*)
      | :(?P<line>[1-9]\d{0,6})(?:-(?P<end>[1-9]\d{0,6})|:(?P<col>[1-9]\d{0,4}))?(?!\d)
      | \#L(?P<hline>[1-9]\d{0,6})(?:-L?(?P<hend>[1-9]\d{0,6}))?(?!\d)
    )
    """,
    re.VERBOSE,
)

_SQLITE_ASCII_NOCASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

# Recognized two-letter dotted prose abbreviations whose second letter collides
# with a single-letter extension in ``QUERY_CITATION_EXTENSIONS`` (``c``, ``h``,
# ``m``, ``r``). ``a.m.`` / ``p.m.`` are case-insensitive; ``D.C.``, ``B.C.``,
# and ``H.R.`` match uppercase only so lowercase C filenames followed by
# sentence punctuation (``review d.c.``, ``fix b.c.``, ``fix x.c.``) stay valid.
_DOTTED_TWO_LETTER_ABBREVS_CI: frozenset[str] = frozenset({"a.m", "p.m"})
_DOTTED_TWO_LETTER_ABBREVS_UPPER: frozenset[str] = frozenset({"D.C", "B.C", "H.R"})


def coerce_nonneg_int_overlap(raw: object) -> tuple[int, bool]:
    """Return ``(normalized_nonneg_int, is_canonical_nonneg_int)`` for an overlap field.

    Only a genuine non-boolean ``int >= 0`` is canonical; ``None`` normalizes to
    ``(0, True)`` for nullable SQLite reads, while malformed persisted values
    (such as ``"bad"``, ``3.5``, ``True``, or ``-4``) normalize to ``(0, False)``
    so search/stripping never raises ``TypeError`` and reindexing knows the
    persisted column needs repair.
    """
    if raw is None:
        return 0, True
    if isinstance(raw, int) and not isinstance(raw, bool):
        return (raw, True) if raw >= 0 else (0, False)
    return 0, False


def strip_text_overlap(body: str, overlap_before: object, overlap_after: object) -> str:
    """Strip borrowed ``overlap_before`` / ``overlap_after`` slices defensively from *body*."""
    if not body:
        return ""
    ob, _ = coerce_nonneg_int_overlap(overlap_before)
    oa, _ = coerce_nonneg_int_overlap(overlap_after)
    if ob <= 0 and oa <= 0:
        return body
    total = len(body)
    start = min(ob, total)
    end = max(start, total - oa)
    if ob > 0:
        while start < end and body[start] in ("\r", "\n"):
            start += 1
    if oa > 0:
        while end > start and body[end - 1] in ("\r", "\n"):
            end -= 1
    return body[start:end]


def sqlite_ascii_nocase(value: str) -> str:
    """Fold ASCII ``A-Z`` to ``a-z`` without stripping whitespace, matching SQLite ``NOCASE``."""
    return value.translate(_SQLITE_ASCII_NOCASE)


class QueryCitations(NamedTuple):
    """File citations parsed out of a search query string."""

    paths: tuple[str, ...]
    remaining_query: str
    line_ranges: tuple[tuple[str, int, int], ...] = ()
    symbols: tuple[tuple[str, tuple[str, ...]], ...] = ()
    content_query: str = ""


class CitedOccurrence(NamedTuple):
    """One cited file occurrence in a query with its isolated text window and pin."""

    path: str
    window: str
    line_range: tuple[int, int] | None = None
    sym_parts: tuple[str, ...] = ()
    repeat_count: int = 1
    prefix: str | None = None
    query_pos: int | None = None
    extra_query_positions: tuple[int, ...] = ()


def mask_query_urls(query: str) -> str:
    """Replace URL spans in *query* with equal-length spaces to preserve raw offsets."""
    if not query:
        return query
    return _QUERY_URL_RE.sub(lambda m: " " * len(m[0]), query)


def _extract_attachable_spaced_prefix(window_up_to_path_end: str, norm: str) -> str:
    """Return the spaced-filename prefix immediately preceding *norm* in *window_up_to_path_end*.

    Returns ``""`` whenever a citation delimiter or path prefix (such as
    `` ` ``, ``*``, ``file:``, ``@``, ``./``, ``~/``, or leading ``/``)
    separates preceding words from *norm*, or when preceding text was a masked
    URL. Preserves trailing and internal spaces so distinct spacing or wrappers
    never collide during occurrence deduplication.
    """
    if not window_up_to_path_end or not norm:
        return ""
    folded = re.sub(r"/+", "/", fold_path_form(window_up_to_path_end).replace("\\", "/"))
    if len(folded) <= len(norm):
        return ""
    if folded.endswith(norm):
        head = folded[: -len(norm)]
    else:
        cf_folded = canonical_caseless_path(folded)
        cf_norm = canonical_caseless_path(norm)
        if len(cf_folded) <= len(cf_norm) or not cf_folded.endswith(cf_norm):
            return ""
        bmap = _folded_boundary_map(folded, cf_folded)
        split_idx = bmap.get(len(cf_folded) - len(cf_norm))
        if split_idx is None or split_idx <= 0:
            return ""
        head = folded[:split_idx]
    if not head.endswith(" ") or not head.strip():
        return ""
    return head.lstrip()


class _CitationOccurrenceLimiter:
    """Bounded selector preserving distinct targets, first pins, and prefix+pin pairs."""

    def __init__(self) -> None:
        self.occurrences: list[CitedOccurrence] = []
        self.ordered_paths: list[str] = []
        self.dropped_non_duplicate = False
        self._seen_paths: set[str] = set()
        self._seen_pinned_paths: set[str] = set()
        self._seen_path_line_pins: dict[str, set[tuple[int, int]]] = {}
        self._seen_path_sym_pins: dict[str, set[tuple[str, ...]]] = {}
        self._seen_exact_occ: set[tuple[str, str, tuple[int, int] | None, tuple[str, ...]]] = set()
        self._seen_tails_by_depth: dict[tuple[int, str], set[str]] = {}
        self._seen_pinned_tails_by_depth: dict[tuple[int, str], set[str]] = {}
        self._tail_pin_counts: dict[tuple[int, str, str], int] = {}
        self._seen_tail_pins: set[tuple[int, str, str, tuple[int, int] | None, tuple[str, ...]]] = (
            set()
        )
        self._idx_by_occ_key: dict[
            tuple[str, str, tuple[int, int] | None, tuple[str, ...]], int
        ] = {}
        self._first_idx_by_prefix_norm: dict[tuple[str, str, bool], int] = {}
        self._extra_pos_lists: dict[int, list[int]] = {}
        self._extra_pos_sets: dict[int, set[int]] = {}
        self._extra_pin_occurrences = 0

    def _record_extra_positions(
        self,
        occ_idx: int,
        query_pos: int | None,
        extra_query_positions: tuple[int, ...],
    ) -> None:
        prev = self.occurrences[occ_idx]
        head = prev.query_pos
        pos_list = self._extra_pos_lists.get(occ_idx)
        pos_set = self._extra_pos_sets.get(occ_idx)

        def _push(pos: int) -> None:
            nonlocal head, pos_list, pos_set
            if head is None:
                head = pos
                self.occurrences[occ_idx] = self.occurrences[occ_idx]._replace(query_pos=pos)
                return
            if pos == head:
                return
            if pos_set is None:
                pos_list = list(prev.extra_query_positions)
                pos_set = set(pos_list)
                self._extra_pos_lists[occ_idx] = pos_list
                self._extra_pos_sets[occ_idx] = pos_set
            if pos not in pos_set and pos_list is not None:
                pos_set.add(pos)
                pos_list.append(pos)

        if query_pos is not None:
            _push(query_pos)
        for extra_pos in extra_query_positions:
            _push(extra_pos)

    def materialized_occurrences(self) -> list[CitedOccurrence]:
        if not self._extra_pos_lists:
            return list(self.occurrences)
        out = list(self.occurrences)
        for idx, extra_list in self._extra_pos_lists.items():
            if extra_list:
                out[idx] = out[idx]._replace(extra_query_positions=tuple(extra_list))
        return out

    def admit(
        self,
        *,
        inter_prefix: str,
        norm: str,
        occ_window: str,
        occ_range: tuple[int, int] | None,
        sym_parts: tuple[str, ...],
        repeat_count: int = 1,
        query_pos: int | None = None,
        extra_query_positions: tuple[int, ...] = (),
    ) -> bool:
        if norm not in self._seen_paths and len(self._seen_paths) >= MAX_QUERY_CITED_PATHS:
            self.dropped_non_duplicate = True
            return False

        has_pin = occ_range is not None or bool(sym_parts)
        occ_key = (inter_prefix, norm, occ_range, sym_parts)
        prefix_norm_key = (inter_prefix, norm, has_pin)
        if occ_key in self._seen_exact_occ:
            exact_idx = self._idx_by_occ_key.get(occ_key)
            if exact_idx is not None:
                prev = self.occurrences[exact_idx]
                self.occurrences[exact_idx] = prev._replace(
                    repeat_count=prev.repeat_count + repeat_count
                )
                self._record_extra_positions(exact_idx, query_pos, extra_query_positions)
            return False

        clean_body = inter_prefix.rstrip(" ")
        trailing_ws = inter_prefix[len(clean_body) :]
        prefix_tokens = [
            stripped
            for tok in clean_body.replace("/", " ").split()
            if (stripped := tok.lstrip("`\"'([*"))
        ]
        if not prefix_tokens:
            candidate_tails: list[tuple[int, str]] = [(0, "")]
        else:
            candidate_tails = [
                (
                    depth,
                    canonical_caseless_path(" ".join(prefix_tokens[-depth:])) + trailing_ws,
                )
                for depth in _SPACED_TAIL_DEPTHS
                if len(prefix_tokens) >= depth
            ]
            raw_full = clean_body + trailing_ws
            full_key = (
                raw_full
                if len(raw_full) <= 256
                else hashlib.sha1(raw_full.encode("utf-8"), usedforsecurity=False).hexdigest()
            )
            candidate_tails.append((-1, full_key))

        is_first_path = norm not in self._seen_paths
        is_first_pin_path = has_pin and norm not in self._seen_pinned_paths
        path_line_pins = self._seen_path_line_pins.setdefault(norm, set())
        path_sym_pins = self._seen_path_sym_pins.setdefault(norm, set())
        is_novel_bare_line_pin = (
            occ_range is not None
            and occ_range not in path_line_pins
            and len(path_line_pins) < MAX_QUERY_CITED_PINS
        )
        is_novel_bare_sym_pin = (
            bool(sym_parts)
            and sym_parts not in path_sym_pins
            and len(path_sym_pins) < MAX_QUERY_CITED_PINS
        )
        is_novel_bare_pin = is_novel_bare_line_pin or is_novel_bare_sym_pin

        novel_tails: list[tuple[int, str]] = []
        novel_pinned_tails: list[tuple[int, str]] = []
        for depth, tail_str in candidate_tails:
            bucket = self._seen_tails_by_depth.setdefault((depth, norm), set())
            if tail_str not in bucket and (depth == 0 or len(bucket) < MAX_QUERY_CITED_PATHS):
                novel_tails.append((depth, tail_str))
            if has_pin:
                pbucket = self._seen_pinned_tails_by_depth.setdefault((depth, norm), set())
                if tail_str not in pbucket and (depth == 0 or len(pbucket) < MAX_QUERY_CITED_PATHS):
                    novel_pinned_tails.append((depth, tail_str))

        is_reserved = (
            is_first_path
            or is_first_pin_path
            or is_novel_bare_pin
            or bool(novel_tails)
            or bool(novel_pinned_tails)
        )
        can_take_extra_pin = False
        if (
            not is_reserved
            and has_pin
            and self._extra_pin_occurrences < MAX_QUERY_CITED_OCCURRENCES
        ):
            for depth, tail_str in candidate_tails:
                if tail_str in self._seen_tails_by_depth.get((depth, norm), ()):
                    tpin_id = (depth, norm, tail_str, occ_range, sym_parts)
                    tcount_key = (depth, norm, tail_str)
                    if (
                        tpin_id not in self._seen_tail_pins
                        and self._tail_pin_counts.get(tcount_key, 0) < MAX_QUERY_CITED_PINS
                    ):
                        can_take_extra_pin = True
                        break

        if not (is_reserved or can_take_extra_pin):
            self.dropped_non_duplicate = True
            if prefix_norm_key in self._first_idx_by_prefix_norm:
                idx = self._first_idx_by_prefix_norm[prefix_norm_key]
                prev = self.occurrences[idx]
                self.occurrences[idx] = prev._replace(repeat_count=prev.repeat_count + repeat_count)
                self._record_extra_positions(idx, query_pos, extra_query_positions)
            return False

        self._seen_exact_occ.add(occ_key)
        if is_first_path:
            self._seen_paths.add(norm)
            self.ordered_paths.append(norm)
        if has_pin:
            self._seen_pinned_paths.add(norm)
        if is_novel_bare_line_pin and occ_range is not None:
            path_line_pins.add(occ_range)
        if is_novel_bare_sym_pin and sym_parts:
            path_sym_pins.add(sym_parts)
        for depth, tail_str in novel_tails:
            self._seen_tails_by_depth.setdefault((depth, norm), set()).add(tail_str)
        for depth, tail_str in novel_pinned_tails:
            self._seen_pinned_tails_by_depth.setdefault((depth, norm), set()).add(tail_str)
        if has_pin:
            for depth, tail_str in candidate_tails:
                if tail_str in self._seen_tails_by_depth.get((depth, norm), ()):
                    tpin_id = (depth, norm, tail_str, occ_range, sym_parts)
                    if tpin_id not in self._seen_tail_pins:
                        self._seen_tail_pins.add(tpin_id)
                        tcount_key = (depth, norm, tail_str)
                        self._tail_pin_counts[tcount_key] = (
                            self._tail_pin_counts.get(tcount_key, 0) + 1
                        )
        if not is_reserved:
            self._extra_pin_occurrences += 1
        occ_idx = len(self.occurrences)
        self._idx_by_occ_key[occ_key] = occ_idx
        if prefix_norm_key not in self._first_idx_by_prefix_norm:
            self._first_idx_by_prefix_norm[prefix_norm_key] = occ_idx
        self.occurrences.append(
            CitedOccurrence(
                path=norm,
                window=occ_window,
                line_range=occ_range,
                sym_parts=sym_parts,
                repeat_count=max(1, repeat_count),
                prefix=inter_prefix,
                query_pos=query_pos,
            )
        )
        if extra_query_positions:
            self._record_extra_positions(occ_idx, None, extra_query_positions)
        return True


def bound_cited_occurrences_with_status(
    occurrences: Sequence[CitedOccurrence],
) -> tuple[list[CitedOccurrence], list[str], bool]:
    """Return ``(bounded_occurrences, ordered_distinct_paths, dropped_non_duplicate)``."""
    limiter = _CitationOccurrenceLimiter()
    for occ in occurrences:
        masked_win = mask_query_urls(occ.window) if occ.window else occ.window
        if occ.prefix is not None:
            inter_prefix = occ.prefix
        elif not masked_win:
            inter_prefix = ""
        else:
            matched_end: int | None = None
            cf_occ_path = canonical_caseless_path(occ.path)
            for cite in _iter_validated_query_citations(occ.window, url_masked=masked_win):
                if cite.norm == occ.path or canonical_caseless_path(cite.norm) == cf_occ_path:
                    matched_end = cite.path_end
            if matched_end is not None:
                inter_prefix = _extract_attachable_spaced_prefix(masked_win[:matched_end], occ.path)
            else:
                inter_prefix = _extract_attachable_spaced_prefix(masked_win, occ.path)
                if not inter_prefix:
                    win_norm = fold_path_form(masked_win).replace("\\", "/")
                    p_pos = win_norm.rfind(occ.path)
                    if p_pos > 0:
                        inter_prefix = _extract_attachable_spaced_prefix(
                            win_norm[: p_pos + len(occ.path)], occ.path
                        )
        limiter.admit(
            inter_prefix=inter_prefix,
            norm=occ.path,
            occ_window=masked_win,
            occ_range=occ.line_range,
            sym_parts=occ.sym_parts,
            repeat_count=occ.repeat_count,
            query_pos=occ.query_pos,
            extra_query_positions=occ.extra_query_positions,
        )
    return limiter.materialized_occurrences(), limiter.ordered_paths, limiter.dropped_non_duplicate


def bound_cited_occurrences(
    occurrences: Sequence[CitedOccurrence],
) -> tuple[list[CitedOccurrence], list[str]]:
    """Return ``(bounded_occurrences, ordered_distinct_paths)`` preserving prefix+pin pairs."""
    bounded, ordered, _dropped = bound_cited_occurrences_with_status(occurrences)
    return bounded, ordered


def _normalize_cited_segments(path: str) -> str:
    """Normalize *path* separators and trim leading ``@``, ``~/``, ``./``, and outer slashes."""
    norm = fold_path_form(path).replace("\\", "/")
    if norm.startswith("@"):
        norm = norm[1:]
    while "//" in norm:
        norm = norm.replace("//", "/")
    if norm.startswith("~/"):
        norm = norm[2:]
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.strip("/")


def _consume_trailing_korean_postposition(query: str, end: int) -> int:
    """Advance *end* past an immediately attached Korean postposition (NFC or NFD)."""
    if end >= len(query):
        return end
    if not _citation_regexes_ready:
        _ensure_citation_regexes()
    ch = query[end]
    if "\uac00" <= ch <= "\ud7a3":
        ko_m = _QUERY_KO_POSTPOSITION_RE.match(query, end)
        return ko_m.end() if ko_m is not None else end
    if "\u1100" <= ch <= "\u11ff":
        jamo_end = end
        while jamo_end < len(query) and "\u1100" <= query[jamo_end] <= "\u11ff":
            jamo_end += 1
        if jamo_end < len(query) and (
            query[jamo_end].isalnum()
            or query[jamo_end] == "_"
            or "\u3130" <= query[jamo_end] <= "\u318f"
        ):
            return end
        nfc_run = unicodedata.normalize("NFC", query[end:jamo_end])
        ko_m = _QUERY_KO_POSTPOSITION_RE.fullmatch(nfc_run)
        return jamo_end if ko_m is not None else end
    return end


class _ValidatedQueryCitation(NamedTuple):
    """One validated citation match in *query* with normalized path and raw span."""

    norm: str
    start: int
    end: int
    path_end: int
    occ_range: tuple[int, int] | None
    sym_parts: tuple[str, ...]


def _iter_validated_query_citations(
    query: str,
    *,
    url_masked: str | None = None,
) -> Iterator[_ValidatedQueryCitation]:
    """Yield validated citation spans, coordinates, and normalized paths from *query*."""
    if not query:
        return
    if not _citation_regexes_ready:
        _ensure_citation_regexes()
    base_masked = (
        url_masked
        if url_masked is not None
        else _QUERY_URL_RE.sub(lambda m: " " * len(m[0]), query)
    )
    masked = _QUERY_MD_EMPH_RE.sub(
        lambda m: " " * len(m[1]) + m[2] + " " * len(m[1]),
        base_masked,
    )
    masked = _QUERY_FILE_PREFIX_RE.sub(lambda m: " " * len(m[0]), masked)

    prev_end = 0
    for m in _QUERY_CITATION_RE.finditer(masked):
        if m["ext"].lower() not in QUERY_CITATION_EXTENSIONS:
            continue
        raw_slash = m["path"].replace("\\", "/")
        if ".." in raw_slash.split("/"):
            continue
        norm = _normalize_cited_segments(m["path"])
        if not norm or ("/" not in norm and "@" in norm):
            continue
        symbol = m["symbol"]
        sym_parts = tuple(part for part in re.split(r"(?:::|\.)", symbol) if part) if symbol else ()
        line_raw = m["line"] or m["hline"]
        end_raw = m["end"] or m["hend"]
        occ_range: tuple[int, int] | None = None
        if line_raw is not None:
            start_n = int(line_raw)
            end_n = max(start_n, int(end_raw)) if end_raw is not None else start_n
            occ_range = (start_n, end_n)

        start, end = m.start(), m.end()
        has_file_prefix = (
            start >= 5
            and query[start - 5 : start].lower() == "file:"
            and masked[start - 5 : start] == "     "
        )
        has_backtick_wrap = (
            start > 0 and end < len(query) and query[start - 1] == "`" and query[end] == "`"
        )
        if (
            len(m["ext"]) == 1
            and occ_range is None
            and not sym_parts
            and not has_file_prefix
            and not has_backtick_wrap
            and "/" not in raw_slash
            and not query[start:end].startswith("@")
        ):
            stem_parts = norm[: -(len(m["ext"]) + 1)].split(".")
            if stem_parts and all(len(part) == 1 and part.isalpha() for part in stem_parts):
                is_known_abbrev = (
                    norm.lower() in _DOTTED_TWO_LETTER_ABBREVS_CI
                    or norm in _DOTTED_TWO_LETTER_ABBREVS_UPPER
                )
                has_trailing_dot = end < len(query) and query[end] == "."
                if is_known_abbrev or (len(stem_parts) >= 2 and has_trailing_dot):
                    continue

        if has_file_prefix:
            start -= 5
        if start > 0 and end < len(query) and query[start - 1] == "`" and query[end] == "`":
            start -= 1
            end += 1
        elif (
            start >= 2
            and end + 1 < len(query)
            and query[start - 2 : start] == "**"
            and query[end : end + 2] == "**"
        ):
            start -= 2
            end += 2
        elif start > 0 and end < len(query) and query[start - 1] == "*" and query[end] == "*":
            start -= 1
            end += 1
        elif end < len(query):
            # Include closing backticks or markdown emphasis stars that opened
            # before a spaced filename prefix inside the current window.
            win_head = base_masked[prev_end:start]
            if query[end] == "`":
                close_end = end
                while close_end < len(query) and query[close_end] == "`":
                    close_end += 1
                close_ticks = close_end - end
                if 1 <= close_ticks <= 3:
                    tick_runs = [len(tm[0]) for tm in re.finditer(r"`+", win_head)]
                    if tick_runs.count(close_ticks) % 2 == 1:
                        end = close_end
            elif query[end] == "*":
                close_end = end
                while close_end < len(query) and query[close_end] == "*":
                    close_end += 1
                close_stars = close_end - end
                if 1 <= close_stars <= 3 and (
                    close_end >= len(query) or not _is_citation_continuation_char(query[close_end])
                ):
                    star_runs = [len(sm[0]) for sm in re.finditer(r"\*+", win_head)]
                    if star_runs.count(close_stars) % 2 == 1:
                        end = close_end
        end = _consume_trailing_korean_postposition(query, end)
        prev_end = end
        yield _ValidatedQueryCitation(
            norm=norm,
            start=start,
            end=end,
            path_end=m.end("path"),
            occ_range=occ_range,
            sym_parts=sym_parts,
        )


def parse_query_citation_occurrences(
    query: str,
) -> tuple[QueryCitations, tuple[CitedOccurrence, ...]]:
    """Parse *query* into :class:`QueryCitations` plus per-occurrence windows and pins.

    Each :class:`CitedOccurrence` carries the non-overlapping query slice ending
    at that citation so two spaced paths sharing a parsed suffix (such as
    ``My Notes/plan.md:10 Other Notes/plan.md:90``) resolve their spaced
    prefixes independently without cross-pairing their line or symbol pins.
    """
    if not query:
        return QueryCitations((), ""), ()
    url_masked = mask_query_urls(query)
    found_paths: dict[str, None] = {}
    cand_ranges_by_norm: dict[str, list[tuple[int, tuple[str, int, int]]]] = {}
    seen_line_ranges: set[tuple[str, int, int]] = set()
    cand_syms_by_norm: dict[str, list[tuple[int, tuple[str, tuple[str, ...]]]]] = {}
    seen_symbols: set[tuple[str, tuple[str, ...]]] = set()
    range_ord = 0
    sym_ord = 0
    occ_limiter = _CitationOccurrenceLimiter()
    emitted_content_cites: set[tuple[str, str]] = set()
    emitted_cite_norms: set[str] = set()
    replacements: list[tuple[int, int, str]] = []
    needs_content_fallback = False
    prev_occ_end = 0

    for cite in _iter_validated_query_citations(query, url_masked=url_masked):
        norm = cite.norm
        start, end = cite.start, cite.end
        occ_range = cite.occ_range
        sym_parts = cite.sym_parts

        occ_window = url_masked[prev_occ_end:end]
        inter_prefix = _extract_attachable_spaced_prefix(
            url_masked[prev_occ_end : cite.path_end], norm
        )
        prev_occ_end = end

        keep_path = norm in found_paths or len(found_paths) < MAX_QUERY_CITED_PATHS
        if keep_path:
            found_paths[norm] = None
            if occ_range is not None:
                pin_key = (norm, occ_range[0], occ_range[1])
                norm_ranges = cand_ranges_by_norm.setdefault(norm, [])
                if pin_key not in seen_line_ranges and len(norm_ranges) < MAX_QUERY_CITED_PINS:
                    seen_line_ranges.add(pin_key)
                    norm_ranges.append((range_ord, pin_key))
                    range_ord += 1
            if sym_parts:
                sym_key = (norm, sym_parts)
                norm_syms = cand_syms_by_norm.setdefault(norm, [])
                if sym_key not in seen_symbols and len(norm_syms) < MAX_QUERY_CITED_PINS:
                    seen_symbols.add(sym_key)
                    norm_syms.append((sym_ord, sym_key))
                    sym_ord += 1

            occ_limiter.admit(
                inter_prefix=inter_prefix,
                norm=norm,
                occ_window=occ_window,
                occ_range=occ_range,
                sym_parts=sym_parts,
                query_pos=cite.path_end,
            )

        clean_cite_raw = f"{norm} {' '.join(sym_parts)}".strip()
        adjacent_non_space = (start > 0 and not query[start - 1].isspace()) or (
            end < len(query) and not query[end].isspace()
        )
        if keep_path and (query[start:end] != clean_cite_raw or adjacent_non_space):
            needs_content_fallback = True
        emit_cite = ""
        cite_dedup_key = (inter_prefix, clean_cite_raw)
        if (
            keep_path
            and cite_dedup_key not in emitted_content_cites
            and (
                norm not in emitted_cite_norms
                or len(emitted_content_cites) < MAX_QUERY_CITED_PATHS + MAX_QUERY_CITED_OCCURRENCES
            )
        ):
            emitted_content_cites.add(cite_dedup_key)
            emitted_cite_norms.add(norm)
            emit_cite = clean_cite_raw
        replacements.append((start, end, emit_cite))

    if not found_paths:
        return QueryCitations((), query), ()

    selected_ranges: list[tuple[int, tuple[str, int, int]]] = []
    for norm_p in found_paths:
        entries_r = cand_ranges_by_norm.get(norm_p)
        if entries_r and len(selected_ranges) < MAX_QUERY_CITED_PINS:
            selected_ranges.append(entries_r[0])
    if len(selected_ranges) < MAX_QUERY_CITED_PINS:
        rest_r = sorted(
            (entry for entries_r in cand_ranges_by_norm.values() for entry in entries_r[1:]),
            key=lambda item: item[0],
        )
        selected_ranges.extend(rest_r[: MAX_QUERY_CITED_PINS - len(selected_ranges)])
    selected_ranges.sort(key=lambda item: item[0])

    selected_syms: list[tuple[int, tuple[str, tuple[str, ...]]]] = []
    for norm_p in found_paths:
        entries_s = cand_syms_by_norm.get(norm_p)
        if entries_s and len(selected_syms) < MAX_QUERY_CITED_PINS:
            selected_syms.append(entries_s[0])
    if len(selected_syms) < MAX_QUERY_CITED_PINS:
        rest_s = sorted(
            (entry for entries_s in cand_syms_by_norm.values() for entry in entries_s[1:]),
            key=lambda item: item[0],
        )
        selected_syms.extend(rest_s[: MAX_QUERY_CITED_PINS - len(selected_syms)])
    selected_syms.sort(key=lambda item: item[0])

    rem_pieces: list[str] = []
    content_pieces: list[str] = []
    cursor = 0
    for start, end, clean_cite in replacements:
        if start >= cursor:
            prefix_slice = query[cursor:start]
            rem_pieces.append(prefix_slice)
            rem_pieces.append(" ")
            content_pieces.append(prefix_slice)
            content_pieces.append(f" {clean_cite} " if clean_cite else " ")
            cursor = end
    tail_slice = query[cursor:]
    rem_pieces.append(tail_slice)
    content_pieces.append(tail_slice)

    kept_rem = [
        tok for tok in "".join(rem_pieces).split() if any(ch.isalnum() or ch == "_" for ch in tok)
    ]
    content_fallback = ""
    if needs_content_fallback:
        kept_content = [
            tok
            for tok in "".join(content_pieces).split()
            if any(ch.isalnum() or ch == "_" for ch in tok)
        ]
        candidate_content = " ".join(kept_content)
        if candidate_content != query:
            content_fallback = candidate_content

    return (
        QueryCitations(
            tuple(found_paths),
            " ".join(kept_rem),
            tuple(item[1] for item in selected_ranges),
            tuple(item[1] for item in selected_syms),
            content_fallback,
        ),
        tuple(occ_limiter.materialized_occurrences()),
    )


def parse_query_citations(query: str) -> QueryCitations:
    """Extract file/path citations with known extensions from *query*.

    Recognizes ``pipeline.py``, ``pipeline.py:1700``, ``pipeline.py#L10-L20``,
    ``code_refs.py::CodeVerifier``, dynamic route filenames like ``app/[id].tsx``,
    and POSIX/Windows relative or absolute paths without requiring backticks.
    URLs, ``..`` parent traversals, email-like tokens, and unknown extensions are
    ignored so ordinary prose queries return ``QueryCitations((), query)``.

    Each cited line range (``line_ranges``) and ``::Symbol`` suffix (``symbols``,
    matched strictly on ASCII identifier characters so trailing Korean particles
    stay separate) remains paired with its own normalized path. When coordinates
    or prefixes (``:line``, ``#L``, ``::Symbol``, ``@``, ``file:``, ``~/``) were
    present, ``content_query`` carries the coordinate-stripped query so the
    content leg still matches prose notes citing the bare file path.
    """
    return parse_query_citation_occurrences(query)[0]


def cited_path_matches_source(
    norm_cited: str,
    source_path: str | None,
    *,
    casefold: bool = False,
) -> bool:
    """True when normalized *norm_cited* matches *source_path* on a segment boundary."""
    if not norm_cited or not source_path:
        return False
    norm_source = _normalize_cited_segments(source_path)
    if not norm_source:
        return False
    if casefold:
        folded_source = canonical_caseless_path(norm_source)
        folded_cited = canonical_caseless_path(norm_cited)
        return (
            folded_source == folded_cited
            or folded_source.endswith("/" + folded_cited)
            or folded_source.endswith("/@" + folded_cited)
        )
    return (
        norm_source == norm_cited
        or norm_source.endswith("/" + norm_cited)
        or norm_source.endswith("/@" + norm_cited)
    )


ClaimedSpan = tuple[int, int, bool]


class SpacedCitationMatch(NamedTuple):
    """One segment-valid occurrence of a spaced *source_path* suffix in *raw_query*."""

    suffix: str
    span: tuple[int, int]
    line_range: tuple[int, int] | None = None
    sym_parts: tuple[str, ...] = ()
    raw_end: int = 0
    raw_start: int = 0


class PreparedSpacedQuery(NamedTuple):
    """Pre-normalized query buffers for linear-time spaced-suffix scanning."""

    norm_query: str
    cf_query: str
    folded_to_orig: dict[int, int] | None
    norm_to_raw: list[int] | None = None


def extract_spaced_query_words(text: str) -> set[str]:
    """Return canonical-caseless word runs in *text* for ``O(1)`` spaced-suffix pruning."""
    if not text:
        return set()
    if not _citation_regexes_ready:
        _ensure_citation_regexes()
    return set(_W_MARK_WORD_RE.findall(canonical_caseless_path(text.replace("\\", "/"))))


def spaced_prefix_words_in_set(cf_sfx: str, cf_cited: str, allowed_words: set[str]) -> bool:
    """True when every word run of *cf_sfx* preceding *cf_cited* appears in *allowed_words*."""
    if len(cf_sfx) <= len(cf_cited):
        return True
    if not _citation_regexes_ready:
        _ensure_citation_regexes()
    prefix_cf = cf_sfx[: -len(cf_cited)]
    return all(w in allowed_words for w in _W_MARK_WORD_RE.findall(prefix_cf))


_CITATION_LEFT_CONTINUATION_PUNCT = frozenset("._+-~$}%>")


def _is_citation_continuation_char(ch: str) -> bool:
    """True when *ch* continues a filename/token segment under ``_QUERY_CITATION_RE``."""
    return (
        ch.isalnum()
        or ch in _CITATION_LEFT_CONTINUATION_PUNCT
        or unicodedata.category(ch).startswith("M")
    )


def _is_clean_wrapper_left_edge(haystack: str, idx: int) -> bool:
    """True when *idx* sits at start-of-string or after a valid non-path boundary."""
    if idx <= 0:
        return True
    before = haystack[idx - 1]
    return not _is_citation_continuation_char(before) and before not in "/:@*"


def _has_balanced_emphasis_wrapper(haystack: str, left_idx: int, end_pos: int) -> bool:
    """True when 1..3 ``*`` before *left_idx* sit on a clean edge and close after *end_pos*."""
    if left_idx <= 0 or haystack[left_idx - 1] != "*":
        return False
    star_start = left_idx - 1
    while star_start > 0 and haystack[star_start - 1] == "*":
        star_start -= 1
    n_stars = left_idx - star_start
    if n_stars > 3 or not _is_clean_wrapper_left_edge(haystack, star_start):
        return False
    coord_m = _QUERY_COORD_TAIL_RE.match(haystack, end_pos)
    tail_end = coord_m.end() if coord_m is not None else end_pos
    if haystack[tail_end : tail_end + n_stars] != "*" * n_stars:
        return False
    after_idx = tail_end + n_stars
    if after_idx < len(haystack):
        after_ch = haystack[after_idx]
        if _is_citation_continuation_char(after_ch) or after_ch == "*":
            return False
    return True


def _is_valid_left_wrapper_edge(haystack: str, left_idx: int, end_pos: int) -> bool:
    """True when *left_idx* sits on a clean left edge or balanced markdown emphasis."""
    return _is_clean_wrapper_left_edge(haystack, left_idx) or _has_balanced_emphasis_wrapper(
        haystack, left_idx, end_pos
    )


def _strip_attached_citation_prefix(haystack: str, pos: int) -> int | None:
    """Return the outer left offset before any attached ``file:`` / path leader at *pos*.

    Recognizes ``file:/`` (and ``file:./``, ``file:~/``, ``file:@``,
    ``file:[A-Za-z]:/``) before checking Windows drive letters so ``e:/`` inside
    ``file:/My plan.md`` is never misread as drive ``e:``. Returns ``None`` when
    ``haystack[:pos]`` ends with an invalid continuation character or conflicting
    directory segment.
    """
    if pos <= 0:
        return 0
    prev = haystack[pos - 1]
    if prev == "@":
        inner_left = pos - 1
    elif prev == "/":
        if pos >= 6 and haystack[pos - 6 : pos].lower() == "file:/":
            return pos - 6
        if pos >= 2 and haystack[pos - 2] in ".~@":
            inner_left = pos - 2
        elif (
            pos >= 3
            and haystack[pos - 2] == ":"
            and haystack[pos - 3].isascii()
            and haystack[pos - 3].isalpha()
        ):
            inner_left = pos - 3
        elif pos == 1:
            return 0
        else:
            prev2 = haystack[pos - 2]
            if prev2.isspace() or prev2 in "`\"'([<\x00" or prev2 == "*":
                inner_left = pos - 1
            else:
                return None
    else:
        inner_left = pos

    if inner_left >= 5 and haystack[inner_left - 5 : inner_left].lower() == "file:":
        return inner_left - 5
    if inner_left == pos:
        if _is_citation_continuation_char(prev) or prev == ":":
            return None
        return pos
    return inner_left


def _has_spaced_citation_boundaries(haystack: str, pos: int, end_pos: int) -> bool:
    """True when ``haystack[pos:end_pos]`` sits on valid left and right path boundaries."""
    if not _citation_regexes_ready:
        _ensure_citation_regexes()
    if end_pos < len(haystack) and _QUERY_RIGHT_PATH_TAIL_RE.match(haystack, end_pos):
        return False
    if pos > 0:
        if haystack[pos - 1] == "*":
            return _has_balanced_emphasis_wrapper(haystack, pos, end_pos)
        outer_left = _strip_attached_citation_prefix(haystack, pos)
        if outer_left is None:
            return False
        if outer_left < pos:
            return _is_valid_left_wrapper_edge(haystack, outer_left, end_pos)
    return True


def _extract_coord_tail(
    norm_query: str, end_pos: int
) -> tuple[tuple[int, int] | None, tuple[str, ...]]:
    """Extract an optional ``:line[-end]``, ``#Lstart[-Lend]``, or ``::Symbol`` tail."""
    coord_m = _QUERY_COORD_TAIL_RE.match(norm_query, end_pos)
    if coord_m is None:
        return None, ()
    sym = coord_m["symbol"]
    sym_parts = tuple(part for part in re.split(r"(?:::|\.)", sym) if part) if sym else ()
    line_raw = coord_m["line"] or coord_m["hline"]
    end_raw = coord_m["end"] or coord_m["hend"]
    occ_range: tuple[int, int] | None = None
    if line_raw is not None:
        start_n = int(line_raw)
        end_n = max(start_n, int(end_raw)) if end_raw is not None else start_n
        occ_range = (start_n, end_n)
    return occ_range, sym_parts


def _iter_composable_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield ``(start, end)`` spans closed under Hangul Jamo NFC composition and marks."""
    n = len(text)
    idx = 0
    while idx < n:
        cp0 = ord(text[idx])
        end = idx + 1
        # Unicode §3.12 Conjoining Jamo: L + V (+ optional T), or LV syllable + T.
        if 0x1100 <= cp0 <= 0x1112 and end < n and 0x1161 <= ord(text[end]) <= 0x1175:
            end += 1
            if end < n and 0x11A8 <= ord(text[end]) <= 0x11C2:
                end += 1
        elif (
            0xAC00 <= cp0 <= 0xD7A3
            and (cp0 - 0xAC00) % 28 == 0
            and end < n
            and 0x11A8 <= ord(text[end]) <= 0x11C2
        ):
            end += 1
        while end < n and unicodedata.category(text[end]).startswith("M"):
            end += 1
        yield idx, end
        idx = end


def _folded_boundary_map(norm_query: str, haystack: str) -> dict[int, int]:
    """Map character offsets in ``canonical_caseless_path(norm_query)`` back to *norm_query*."""
    clusters = [
        (start, canonical_caseless_path(norm_query[start:end]))
        for start, end in _iter_composable_spans(norm_query)
    ]
    n = len(norm_query)
    if "".join(piece for _, piece in clusters) == haystack:
        mapping: dict[int, int] = {}
        f_pos = 0
        for orig_idx, piece in clusters:
            mapping[f_pos] = orig_idx
            f_pos += len(piece)
        mapping[f_pos] = n
        return mapping
    fallback: dict[int, int] = {}
    for k in range(n + 1):
        fallback.setdefault(len(canonical_caseless_path(norm_query[:k])), k)
    return fallback


def _normalize_query_with_raw_map(raw_query: str) -> tuple[str, list[int] | None]:
    """Normalize separators/NFC in *raw_query* and map boundary indices back to *raw_query*."""
    slash_q = raw_query.replace("\\", "/")
    needs_nfc = FOLDS_UNICODE_FORMS and not unicodedata.is_normalized("NFC", slash_q)
    if "//" not in slash_q and not needs_nfc:
        return slash_q, None

    collapsed_chars: list[str] = []
    collapsed_to_raw: list[int] = []
    prev_slash = False
    for r_idx, ch in enumerate(slash_q):
        if ch == "/":
            if prev_slash:
                continue
            prev_slash = True
        else:
            prev_slash = False
        collapsed_chars.append(ch)
        collapsed_to_raw.append(r_idx)
    collapsed_to_raw.append(len(raw_query))
    collapsed = "".join(collapsed_chars)

    if not FOLDS_UNICODE_FORMS or unicodedata.is_normalized("NFC", collapsed):
        return collapsed, collapsed_to_raw

    whole_nfc = unicodedata.normalize("NFC", collapsed)
    nfc_pieces: list[str] = []
    norm_to_raw: list[int] = []
    for start, end in _iter_composable_spans(collapsed):
        piece = unicodedata.normalize("NFC", collapsed[start:end])
        raw_pos = collapsed_to_raw[start]
        nfc_pieces.append(piece)
        norm_to_raw.extend([raw_pos] * len(piece))
    if "".join(nfc_pieces) == whole_nfc:
        norm_to_raw.append(len(raw_query))
        return whole_nfc, norm_to_raw

    # Fallback when cross-cluster canonical reordering changes whole-string NFC output:
    # always preserve ``whole_nfc`` verbatim and derive monotonic raw boundary offsets.
    n_col = len(collapsed)
    fallback_map = [len(raw_query)] * (len(whole_nfc) + 1)
    seen_len = -1
    for k in range(n_col + 1):
        nfc_len = len(unicodedata.normalize("NFC", collapsed[:k]))
        if nfc_len > seen_len:
            raw_k = collapsed_to_raw[k]
            for fill_idx in range(max(0, seen_len + 1), min(nfc_len + 1, len(fallback_map))):
                fallback_map[fill_idx] = raw_k
            seen_len = nfc_len
    fallback_map[len(whole_nfc)] = len(raw_query)
    return whole_nfc, fallback_map


def prepare_spaced_query(raw_query: str, *, need_casefold: bool = True) -> PreparedSpacedQuery:
    """Normalize *raw_query* once for exact and canonical-caseless spaced matching."""
    norm_query, norm_to_raw = _normalize_query_with_raw_map(raw_query)
    if not need_casefold:
        return PreparedSpacedQuery(norm_query, norm_query, None, norm_to_raw)
    cf_query = canonical_caseless_path(norm_query)
    folded_to_orig = None if cf_query == norm_query else _folded_boundary_map(norm_query, cf_query)
    return PreparedSpacedQuery(norm_query, cf_query, folded_to_orig, norm_to_raw)


def prepare_windowed_spaced_query(
    raw_query: str,
    *,
    need_casefold: bool = True,
) -> tuple[PreparedSpacedQuery, dict[str, set[int]]]:
    """Prepare *raw_query* with ``\\x00`` walls at every parsed citation boundary.

    Mirrors ``parse_query_citation_occurrences``'s URL/prefix masking and
    non-overlapping ``prev_occ_end..end`` occurrence windows so overflow
    recovery can never synthesize a spaced filename across two adjacent
    citations (such as ``a.py b.py:10`` matching an indexed ``a.py b.py``),
    while mapping every boundary back to its exact offset in *raw_query*.
    """
    if not raw_query:
        return PreparedSpacedQuery("", "", None, None), {}

    url_masked_raw = _QUERY_URL_RE.sub(lambda m: " " * len(m[0]), raw_query)
    valid_raw_ends_by_path: dict[str, set[int]] = {}
    window_ends: list[int] = []
    for cite in _iter_validated_query_citations(raw_query, url_masked=url_masked_raw):
        valid_raw_ends_by_path.setdefault(cite.norm, set()).add(cite.path_end)
        window_ends.append(cite.end)

    if not window_ends:
        return prepare_spaced_query(url_masked_raw, need_casefold=need_casefold), {}

    pieces: list[str] = []
    win_to_raw: list[int] = []
    prev_end = 0
    for end in window_ends:
        if end > prev_end:
            pieces.append(url_masked_raw[prev_end:end])
            win_to_raw.extend(range(prev_end, end))
            pieces.append("\x00")
            win_to_raw.append(end)
            prev_end = end
    win_to_raw.append(len(raw_query))
    windowed_str = "".join(pieces)

    norm_query, norm_to_win = _normalize_query_with_raw_map(windowed_str)
    norm_to_raw = win_to_raw if norm_to_win is None else [win_to_raw[idx] for idx in norm_to_win]
    if not need_casefold:
        return (
            PreparedSpacedQuery(norm_query, norm_query, None, norm_to_raw),
            valid_raw_ends_by_path,
        )
    cf_query = canonical_caseless_path(norm_query)
    folded_to_orig = None if cf_query == norm_query else _folded_boundary_map(norm_query, cf_query)
    return (
        PreparedSpacedQuery(norm_query, cf_query, folded_to_orig, norm_to_raw),
        valid_raw_ends_by_path,
    )


def merge_disjoint_spans(
    left: Sequence[ClaimedSpan],
    right: Sequence[ClaimedSpan],
) -> list[ClaimedSpan]:
    """Merge two sorted non-overlapping span lists in linear ``O(|left| + |right|)`` time."""
    if not left:
        return list(right)
    if not right:
        return list(left)
    merged: list[ClaimedSpan] = []
    i = 0
    j = 0
    n_left = len(left)
    n_right = len(right)
    while i < n_left and j < n_right:
        if left[i][0] <= right[j][0]:
            merged.append(left[i])
            i += 1
        else:
            merged.append(right[j])
            j += 1
    if i < n_left:
        merged.extend(left[i:])
    if j < n_right:
        merged.extend(right[j:])
    return merged


def scan_spaced_suffix_matches(
    prepared: PreparedSpacedQuery,
    *,
    sfx_orig: str,
    sfx_needle: str,
    is_exact: bool,
    claimed_spans: Sequence[ClaimedSpan] = (),
    first_only: bool = False,
    max_distinct_pins: int = MAX_QUERY_CITED_PINS,
    require_pin: bool = False,
    allowed_raw_ends: set[int] | None = None,
) -> tuple[list[SpacedCitationMatch], list[ClaimedSpan], int, bool]:
    """Scan *prepared* left-to-right for *sfx_needle* with ordered interval traversal.

    Advances one cursor over sorted *claimed_spans* (``O(1)`` amortized overlap
    test per match) and retains at most one unpinned match plus
    ``max_distinct_pins`` distinct pinned matches regardless of query repetition.
    """
    norm_query = prepared.norm_query
    norm_to_raw = prepared.norm_to_raw
    haystack = norm_query if is_exact else prepared.cf_query
    folded_to_orig = None if is_exact else prepared.folded_to_orig

    sfx_len = len(sfx_needle)
    if sfx_len == 0 or "\x00" in sfx_needle:
        return [], [], 0, False

    retained: list[SpacedCitationMatch] = []
    newly_claimed: list[ClaimedSpan] = []
    seen_pin_keys: set[tuple[tuple[int, int] | None, tuple[str, ...]]] = set()
    distinct_pins = 0
    total_matches = 0
    overlapped_exact = False

    n_claimed = len(claimed_spans)
    claim_idx = 0
    start_at = 0

    while True:
        pos = haystack.find(sfx_needle, start_at)
        if pos < 0:
            break
        start_at = pos + 1
        end_pos = pos + sfx_len
        if folded_to_orig is not None:
            orig_start = folded_to_orig.get(pos)
            orig_end = folded_to_orig.get(end_pos)
            if orig_start is None or orig_end is None:
                continue
        else:
            orig_start, orig_end = pos, end_pos
        if not _has_spaced_citation_boundaries(norm_query, orig_start, orig_end):
            continue

        while claim_idx < n_claimed and claimed_spans[claim_idx][1] <= orig_start:
            claim_idx += 1
        if claim_idx < n_claimed and claimed_spans[claim_idx][0] < orig_end:
            if not is_exact and claimed_spans[claim_idx] == (orig_start, orig_end, True):
                overlapped_exact = True
            continue

        occ_range, sym_parts = _extract_coord_tail(norm_query, orig_end)
        has_pin = occ_range is not None or bool(sym_parts)
        if require_pin and not has_pin:
            continue

        raw_start = orig_start if norm_to_raw is None else norm_to_raw[orig_start]
        raw_end = orig_end if norm_to_raw is None else norm_to_raw[orig_end]
        if allowed_raw_ends is not None and raw_end not in allowed_raw_ends:
            continue
        if first_only:
            match = SpacedCitationMatch(
                suffix=sfx_orig,
                span=(orig_start, orig_end),
                line_range=occ_range,
                sym_parts=sym_parts,
                raw_end=raw_end,
                raw_start=raw_start,
            )
            return [match], [(orig_start, orig_end, is_exact)], 1, False

        newly_claimed.append((orig_start, orig_end, is_exact))
        total_matches += 1
        pin_key = (occ_range, sym_parts)
        if pin_key not in seen_pin_keys and (not has_pin or distinct_pins < max_distinct_pins):
            seen_pin_keys.add(pin_key)
            if has_pin:
                distinct_pins += 1
            retained.append(
                SpacedCitationMatch(
                    suffix=sfx_orig,
                    span=(orig_start, orig_end),
                    line_range=occ_range,
                    sym_parts=sym_parts,
                    raw_end=raw_end,
                    raw_start=raw_start,
                )
            )
        start_at = end_pos

    return retained, newly_claimed, total_matches, overlapped_exact


def find_spaced_cited_matches(
    norm_cited: str,
    source_path: str | None,
    raw_query: str,
    *,
    casefold: bool = False,
    claimed_spans: Sequence[tuple[int, int]] = (),
    first_only: bool = False,
    max_distinct_pins: int = MAX_QUERY_CITED_PINS,
) -> list[SpacedCitationMatch]:
    """Return bounded non-overlapping ``/``-aligned spaced suffix matches in *raw_query*."""
    if not norm_cited or not source_path or not raw_query:
        return []
    norm_source = _normalize_cited_segments(source_path)
    if not norm_source or " " not in norm_source:
        return []
    prepared = prepare_spaced_query(raw_query, need_casefold=casefold)
    target_cited = canonical_caseless_path(norm_cited) if casefold else norm_cited

    ordered_claimed: list[ClaimedSpan] = []
    if claimed_spans:
        for c_start, c_end in sorted(claimed_spans):
            if not ordered_claimed or c_start >= ordered_claimed[-1][1]:
                ordered_claimed.append((c_start, c_end, True))
            elif c_end > ordered_claimed[-1][1]:
                prev_s, _prev_e, prev_ex = ordered_claimed[-1]
                ordered_claimed[-1] = (prev_s, c_end, prev_ex)

    found: list[SpacedCitationMatch] = []
    parts = norm_source.split("/")
    for idx in range(len(parts)):
        sfx_orig = "/".join(parts[idx:])
        if " " not in sfx_orig:
            break
        sfx = canonical_caseless_path(sfx_orig) if casefold else sfx_orig
        if not (
            sfx == target_cited
            or sfx.endswith(" " + target_cited)
            or sfx.endswith("/" + target_cited)
        ):
            continue
        retained, newly_claimed, _total, _ov = scan_spaced_suffix_matches(
            prepared,
            sfx_orig=sfx_orig,
            sfx_needle=sfx,
            is_exact=not casefold,
            claimed_spans=ordered_claimed,
            first_only=first_only,
            max_distinct_pins=max_distinct_pins,
        )
        if first_only and retained:
            return retained
        if retained:
            found.extend(retained)
        if newly_claimed and idx + 1 < len(parts) and " " in "/".join(parts[idx + 1 :]):
            ordered_claimed = merge_disjoint_spans(ordered_claimed, newly_claimed)
    found.sort(key=lambda m: (m.span[0], m.span[1]))
    return found


def matched_spaced_cited_path(
    norm_cited: str,
    source_path: str | None,
    raw_query: str,
    *,
    casefold: bool = False,
) -> str | None:
    """Return the ``/``-aligned spaced suffix of *source_path* matched in *raw_query*.

    Recognizes spaced directory or leaf segments (such as ``My Notes/plan.md`` or
    ``My Notes/my plan.md``) that unquoted tokenization split at whitespace.
    Checks longest ``/``-aligned suffixes containing ``" "`` first and enforces
    segment boundaries on both ends so ``Other Notes/plan.md`` and
    ``src/research/pipeline.py`` never false-match.
    """
    matches = find_spaced_cited_matches(
        norm_cited, source_path, raw_query, casefold=casefold, first_only=True
    )
    return matches[0].suffix if matches else None


def decode_tags_column(raw: str) -> list | None:
    """A ``chunks.tags`` value as a list, or ``None`` when it does not hold one."""
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return decoded if isinstance(decoded, list) else None


def tags_column_is_empty(raw: str) -> bool:
    """Whether the chunk reader sees no tags in ``raw`` (SQL: ``memtomem_tags_empty``).

    A ``json_valid()`` guard would not agree with that reader: it rejects the
    ``NaN`` and ``Infinity`` that ``json.dumps`` writes and ``json.loads`` reads.
    """
    return not decode_tags_column(raw)


def source_namespaces_admit(
    namespaces: str | None, namespace: str | None, system_prefixes: Sequence[str]
) -> bool:
    """Whether a source listing keeps a file, given its ``GROUP_CONCAT(DISTINCT namespace)``.

    An explicit ``namespace`` keeps a file when it is one of the comma-split
    tokens. Without one, a file is dropped only when every token is a system
    namespace; an empty aggregate is kept. The split is on the aggregate, not
    per stored value, because namespace values are not comma-free at the
    storage layer (``mem_add(namespace="work,personal")`` stores the comma), and
    ``mem_list`` has always matched such a file under ``work``.
    """
    if namespace:
        return namespace in namespaces.split(",") if namespaces else False
    if not namespaces or not system_prefixes:
        return True
    return any(not has_namespace_prefix(ns, system_prefixes) for ns in namespaces.split(","))


@lru_cache(maxsize=32)
def _decode_prefixes(prefixes_json: str) -> tuple[str, ...]:
    return tuple(json.loads(prefixes_json))


def source_namespaces_admit_sql(
    namespaces: str | None, namespace: str | None, prefixes_json: str
) -> bool:
    """SQL-function adapter for :func:`source_namespaces_admit` (prefixes as a JSON list)."""
    return source_namespaces_admit(namespaces, namespace, _decode_prefixes(prefixes_json))


def placeholders(n: int) -> str:
    """Return ``n`` comma-separated SQL ``?`` placeholders."""
    if n <= 0:
        raise ValueError(f"placeholders() requires n > 0, got {n}")
    return ",".join("?" * n)


def now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def utc_bound(value: datetime) -> str:
    """Render a datetime as a bound comparable against a stored timestamp.

    The ``created_at`` / ``updated_at`` columns hold UTC ISO-8601 strings and
    every filter on them compares **lexically** — SQLite has no datetime type,
    so ``created_at >= ?`` orders by the printed digits. That is temporal
    ordering only while both sides are UTC: a bound left at ``+09:00`` sorts by
    its own wall-clock reading, so ``2026-01-01T00:00:00+09:00``
    (= ``2025-12-31T15:00Z``) compares as *later* than a row written at
    ``2025-12-31T16:00Z``, which actually follows it.

    A naive value is read as UTC, matching how the rest of the storage layer
    treats one.

    Use this for every datetime that becomes a bound on those columns; do not
    call ``.isoformat()`` directly at the call site.
    """
    return utc_stamp(value, timespec="auto")


def utc_stamp(value: datetime, *, timespec: str = "microseconds") -> str:
    """Render a datetime as the canonical stored form of a timestamp column.

    The ROW side of the invariant :func:`utc_bound` describes: bounds compare
    lexically against stored values, so a *stored* timestamp must be UTC and
    canonically rendered just as much as a bound. A row written with its
    caller's offset intact (e.g. an imported bundle's ``+09:00``) sorts by its
    wall-clock digits and lands on the wrong side of every correct bound.

    A naive value is read as UTC, matching :func:`utc_bound`. The default
    ``timespec="microseconds"`` is the precision the ``chunks`` timestamp
    columns are written at; pass the target column's precision explicitly when
    it differs.

    Use this for every datetime that becomes a stored timestamp; do not call
    ``.isoformat()`` directly at the call site.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec=timespec)


def utc_bound_from_iso(value: str, *, field: str, timespec: str = "auto") -> str:
    """Parse a caller-supplied ISO-8601 string into a UTC bound.

    The string counterpart of :func:`utc_bound`, for surfaces that take the
    bound as text and would otherwise bind it to SQL untouched.

    ``timespec`` must match the precision the *target column* is written at,
    because the comparison is lexical. ``query_history.created_at`` is stored
    with ``timespec="seconds"``, so a bound carrying fractional seconds sorts
    after every row inside its own second: a poll at ``12:00:00.500`` would
    miss a run recorded at ``12:00:00.800`` and stored as ``12:00:00+00:00``.
    Flooring the bound to the same precision keeps the whole second on the
    inclusive side. Leave it at ``"auto"`` for columns written at full
    precision, such as ``chunks.created_at``.

    Raises:
        ValueError: the value is not ISO-8601, named by ``field`` so the
            message points at the argument the caller passed.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{field} must be an ISO-8601 timestamp, got {value!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec=timespec)


def escape_like(value: str) -> str:
    """Escape LIKE special characters (``%``, ``_``) in a user-supplied value."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def namespace_sql(ns: NamespaceFilter, column_alias: str = "") -> tuple[str, list]:
    """Build SQL WHERE fragment + params for a NamespaceFilter.

    Explicit forms (``namespaces``, ``pattern``) take priority over the
    default-search ``exclude_prefixes`` fallback — the parse layer is
    responsible for never sending both at once, so this ordering is just
    defensive.

    ``column_alias`` prefixes the ``namespace`` column (pass ``"c."`` when the
    query aliases ``chunks``), mirroring :func:`scope_context_sql`.
    """
    col = f"{column_alias}namespace"
    if ns.namespaces:
        ph = ",".join("?" * len(ns.namespaces))
        return f"{col} IN ({ph})", list(ns.namespaces)
    if ns.pattern:
        escaped = ns.pattern.replace("_", r"\_").replace("*", "%")
        return f"{col} LIKE ? ESCAPE '\\'", [escaped]
    if ns.exclude_prefixes:
        # Belt-and-suspenders cap: the config validator already rejects
        # >10, but if a caller constructs NamespaceFilter directly we still
        # refuse to emit a pathologically long WHERE clause.
        assert len(ns.exclude_prefixes) <= 10, (
            f"namespace_sql: exclude_prefixes has {len(ns.exclude_prefixes)} entries, cap is 10"
        )
        clauses = " AND ".join(f"{col} NOT LIKE ? ESCAPE '\\'" for _ in ns.exclude_prefixes)
        params = [f"{escape_like(p)}%" for p in ns.exclude_prefixes]
        return clauses, params
    return "", []


def quote_ident(name: str) -> str:
    """Quote a SQLite identifier for interpolation into DDL/DML.

    ``reset_all`` interpolates table names discovered from ``sqlite_master``
    (including tables an older binary has never heard of), so bracket quoting
    (``[name]``) is unsafe — a valid identifier containing ``]`` would produce
    invalid SQL and abort a privacy reset. Double-quote with embedded ``"``
    doubled per the SQL standard.

    Lives here rather than in ``sqlite_backend`` so the delegated ops modules
    (which the backend imports) can use it without an import cycle.
    """
    return '"' + name.replace('"', '""') + '"'


def sqlite_file_uri(target: str | os.PathLike[str], *, mode: str) -> str:
    """Authority-free ``file:`` URI for ``sqlite3.connect(..., uri=True)``.

    Every character outside RFC 3986 unreserved characters is percent-encoded,
    separators included, so ``?`` / ``#`` cannot truncate the path as a query
    or fragment and Windows UNC / ``\\\\?\\`` spellings cannot place a host in
    the URI authority (where SQLite rejects non-localhost hosts or strips
    ``localhost``). Does not resolve ``target``; callers that need symlink
    resolution pass an already-resolved path (#4015, #4063).
    """
    return f"file:{quote(os.fspath(target), safe='')}?mode={mode}"
