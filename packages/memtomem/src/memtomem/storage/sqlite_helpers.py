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
from functools import lru_cache
from pathlib import Path, PurePath
from typing import NamedTuple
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
    try:
        resolved = str(resolve_path(p))
    except OSError:
        resolved = str(p)
    return fold_path_form(resolved)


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


def _build_combining_mark_ranges() -> str:
    cps = [cp for cp in range(0x110000) if unicodedata.category(chr(cp)).startswith("M")]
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


_UNICODE_COMBINING_MARKS = _build_combining_mark_ranges()
_W_MARK = rf"\w{_UNICODE_COMBINING_MARKS}"

_QUERY_CITATION_SEGMENT = rf"(?:[{_W_MARK}.@+-]{{1,255}}|\[{{1,2}}[{_W_MARK}.-]{{1,255}}\]{{1,2}}|\([{_W_MARK}.-]{{1,255}}\))"
_QUERY_CITATION_LEAF = rf"(?:[{_W_MARK}.+-]{{1,255}}?|\[{{1,2}}[{_W_MARK}.-]{{1,255}}\]{{1,2}}|\([{_W_MARK}.-]{{1,255}}\))"
_QUERY_CITATION_RE = re.compile(
    rf"""
    (?<![{_W_MARK}/\\.:@~$}}%>*+-])
    @?(?P<path>(?:~[/\\]|\\\\|[A-Za-z]:[/\\]|/)?(?:{_QUERY_CITATION_SEGMENT}[/\\]){{0,64}}{_QUERY_CITATION_LEAF}\.(?P<ext>[A-Za-z][A-Za-z0-9]{{0,9}}))
    (?![A-Za-z0-9_/\\{_UNICODE_COMBINING_MARKS}-]|\.[A-Za-z0-9])
    (?:
        ::(?P<symbol>[A-Za-z_][A-Za-z0-9_]*(?:(?:::|\.)[A-Za-z_][A-Za-z0-9_]*)*)
      | :(?P<line>[1-9]\d{{0,6}})(?:-(?P<end>[1-9]\d{{0,6}})|:(?P<col>[1-9]\d{{0,4}}))?(?!\d)
      | \#L(?P<hline>[1-9]\d{{0,6}})(?:-L?(?P<hend>[1-9]\d{{0,6}}))?(?!\d)
    )?
    """,
    re.VERBOSE,
)
_QUERY_URL_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s<>\"'`]+")
_QUERY_MD_EMPH_RE = re.compile(rf"(?<![{_W_MARK}/\\*])(\*{{1,2}})([^\s*]+)\1(?![{_W_MARK}*])")
_QUERY_FILE_PREFIX_RE = re.compile(
    rf"(?i)(?<![{_W_MARK}/\\.:@~$}}%>*+-])file:(?=[{_W_MARK}@~./\\])"
)
_QUERY_KO_POSTPOSITION_RE = re.compile(
    r"(?:으로부터|로부터|에게서|한테서|에서는|에서도|에서만|에서의|으로는|으로도|으로만|으로의"
    r"|까지는|까지도|까지만|부터는|부터도|에는|에도|에만|로는|로도|로만|로의"
    r"|에서|에게|한테|으로|부터|까지|처럼|보다|마다|조차|마저|이나|이란|이며|이랑|하고"
    r"|을|를|이|가|은|는|에|의|와|과|로|도|만|랑|나|란|며|께)"
    rf"(?![{_W_MARK}\u1100-\u11ff\u3130-\u318f])"
)
_QUERY_RIGHT_PATH_TAIL_RE = re.compile(rf"[A-Za-z0-9_/\\{_UNICODE_COMBINING_MARKS}-]|\.[A-Za-z0-9]")

# Upper bounds on distinct cited file paths and distinct line/symbol pins
# resolved per BM25 query so a pasted multi-frame stack trace or repeated
# single-file pin list stays bounded while still stripping all citations from
# ``remaining_query``.
MAX_QUERY_CITED_PATHS = 16
MAX_QUERY_CITED_PINS = 16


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
    masked = _QUERY_URL_RE.sub(lambda m: " " * len(m[0]), query)
    masked = _QUERY_MD_EMPH_RE.sub(
        lambda m: " " * len(m[1]) + m[2] + " " * len(m[1]),
        masked,
    )
    masked = _QUERY_FILE_PREFIX_RE.sub(lambda m: " " * len(m[0]), masked)
    found_paths: dict[str, None] = {}
    found_line_ranges: dict[tuple[str, int, int], None] = {}
    found_symbols: dict[tuple[str, tuple[str, ...]], None] = {}
    occurrences: list[CitedOccurrence] = []
    seen_pinless_windows: set[tuple[str, str]] = set()
    emitted_content_cites: set[tuple[str, str]] = set()
    replacements: list[tuple[int, int, str]] = []
    needs_content_fallback = False
    prev_occ_end = 0
    max_occurrences = MAX_QUERY_CITED_PATHS + MAX_QUERY_CITED_PINS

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
        if (
            start >= 5
            and query[start - 5 : start].lower() == "file:"
            and masked[start - 5 : start] == "     "
        ):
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
        end = _consume_trailing_korean_postposition(query, end)

        intervening = query[prev_occ_end:start]
        occ_window = query[prev_occ_end:end]
        prev_occ_end = end
        inter_words = intervening.split()
        prev_word = inter_words[-1] if inter_words else ""

        keep_path = norm in found_paths or len(found_paths) < MAX_QUERY_CITED_PATHS
        if keep_path:
            found_paths[norm] = None
            if occ_range is not None:
                pin_key = (norm, occ_range[0], occ_range[1])
                if pin_key in found_line_ranges or len(found_line_ranges) < MAX_QUERY_CITED_PINS:
                    found_line_ranges[pin_key] = None
            if sym_parts:
                sym_key = (norm, sym_parts)
                if sym_key in found_symbols or len(found_symbols) < MAX_QUERY_CITED_PINS:
                    found_symbols[sym_key] = None
            if len(occurrences) < max_occurrences:
                if occ_range is not None or sym_parts:
                    occurrences.append(
                        CitedOccurrence(
                            path=norm,
                            window=occ_window,
                            line_range=occ_range,
                            sym_parts=sym_parts,
                        )
                    )
                else:
                    pw_key = (prev_word, norm)
                    if pw_key not in seen_pinless_windows:
                        seen_pinless_windows.add(pw_key)
                        occurrences.append(CitedOccurrence(path=norm, window=occ_window))

        clean_cite_raw = f"{norm} {' '.join(sym_parts)}".strip()
        adjacent_non_space = (start > 0 and not query[start - 1].isspace()) or (
            end < len(query) and not query[end].isspace()
        )
        if keep_path and (query[start:end] != clean_cite_raw or adjacent_non_space):
            needs_content_fallback = True
        emit_cite = ""
        cite_dedup_key = (prev_word, clean_cite_raw)
        if keep_path and cite_dedup_key not in emitted_content_cites:
            emitted_content_cites.add(cite_dedup_key)
            emit_cite = clean_cite_raw
        replacements.append((start, end, emit_cite))

    if not found_paths:
        return QueryCitations((), query), ()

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
            tuple(found_line_ranges),
            tuple(found_symbols),
            content_fallback,
        ),
        tuple(occurrences),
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
    if not norm_cited or not source_path or not raw_query:
        return None
    norm_source = _normalize_cited_segments(source_path)
    if not norm_source or " " not in norm_source:
        return None
    norm_query = fold_path_form(raw_query).replace("\\", "/")
    while "//" in norm_query:
        norm_query = norm_query.replace("//", "/")
    haystack = canonical_caseless_path(norm_query) if casefold else norm_query
    target_cited = canonical_caseless_path(norm_cited) if casefold else norm_cited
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
        start_at = 0
        while True:
            pos = haystack.find(sfx, start_at)
            if pos < 0:
                break
            start_at = pos + 1
            end_pos = pos + len(sfx)
            if end_pos < len(haystack) and _QUERY_RIGHT_PATH_TAIL_RE.match(haystack, end_pos):
                continue
            if pos > 0:
                prev = haystack[pos - 1]
                if prev.isalnum() or prev in "_-":
                    continue
                if prev == "/":
                    if pos >= 2 and haystack[pos - 2] in ".~":
                        if pos >= 3 and (haystack[pos - 3].isalnum() or haystack[pos - 3] in "_-/"):
                            continue
                    elif (
                        pos >= 2
                        and not haystack[pos - 2].isspace()
                        and haystack[pos - 2] not in "`\"'([@:"
                    ):
                        continue
            return sfx_orig
    return None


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
