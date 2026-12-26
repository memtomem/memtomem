"""CLI: ``mm uninstall`` — wipe local user state separate from the binary.

Removes files under ``~/.memtomem/`` (db, config, fragments, memories, etc.)
and tells the user the exact package-manager command to remove the binary
itself for their detected install context. Does NOT touch external editor
configs (claude.json etc.) — only detects them and reports the paths the
user must clean up manually.

Design notes:

* State vs binary are separated on purpose. Different install contexts
  (uv-tool / uvx / venv-relative / system / unknown) need different
  uninstall commands; we print the right one but never execute, since the
  package manager owns its own permissions and lifecycle.
* If the MCP server is still running (``.server.pid``) OR any other
  process holds a SQLite write lock on the DB (``mm web``, ``mm
  watchdog``, ad-hoc connections) we refuse — deleting an open SQLite
  file under WAL mode risks corruption. ``--force`` overrides. The
  write-lock probe uses ``BEGIN IMMEDIATE`` to catch writers the pid
  file doesn't know about (see ``_check_db_lock``).
* Exception to the ``--force`` override (#1935): the instance registry
  (``instances/`` under the runtime dir). A held sentinel is *positive*
  evidence of a live server — a secondary owns no ``server.pid``, and an
  idle server holds no SQLite write lock, so the two probes above can
  both miss it — and an inconclusive registry probe is fail-closed
  (a timeout never means "empty"). LIVE/UNKNOWN/UNTRUSTED registry
  evidence refuses unconditionally, each with its own remediation
  (#1942, #1938: an untrusted probe path — a redirected registry
  directory, or an unprobeable entry inside it — names itself and asks
  to be removed or repaired; "retry" cannot fix a link or a stray
  subdirectory); ``--force``'s contract
  covers the stale-*pid* heuristic, not positive liveness. The registry's mutation sidecar
  (``instances.registry.lock``) is retained infrastructure: never
  inventoried or deleted (unlinking a lock file re-opens the waiter
  race); it lives in the volatile runtime dir, which self-cleans.
* If config.json is corrupted we fall back to defaults rather than
  aborting — uninstall is itself a recovery path, so it cannot depend on
  a valid config.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal

import click

from memtomem._instance_registry import BarrierTimeout as _BarrierTimeout
from memtomem._instance_registry import (
    acquire_uninstall_lifecycle_barrier as _acquire_lifecycle_barrier,
)
from memtomem._instance_registry import (
    instances_dir as _instances_dir,
    sweep_stale_presence as _sweep_stale_presence,
)
from memtomem._instance_registry import (
    probe_all_for_uninstall as _probe_registry_liveness,
)
from memtomem._runtime_paths import (
    _hint_quote,
    candidate_runtime_dirs,
    runtime_dir,
    scrub_text,
    server_pid_path,
    validate_runtime_dir,
)
from memtomem.cli._db_lock import DbLockState as _DbLockState  # noqa: F401  (test seam)
from memtomem.cli._db_lock import check_db_lock as _check_db_lock
from memtomem.cli._liveness import ServerState, record_narrowed_inventory_warning
from memtomem.cli._liveness import UnsafeProbePathError as _UnsafeProbePathError
from memtomem.cli._liveness import check_server_liveness as _check_server_liveness
from memtomem.cli._liveness import live_daemon_for_pid as _live_daemon_for_pid
from memtomem.cli._liveness import running_daemons_hint as _running_daemons_hint
from memtomem.cli._liveness import probe_pid_file as _probe_pid_file  # noqa: F401  (test seam)
from memtomem.cli._liveness import (
    unlink_stale_pid_file_holding_barrier as _unlink_stale_pid_file_holding_barrier,
)
from memtomem.cli.init_cmd import RuntimeProfile, _runtime_profile

_DEFAULT_STATE_DIR = Path.home() / ".memtomem"
_DEFAULT_DB_NAME = "memtomem.db"
_DB_SIBLING_SUFFIXES = ("", "-wal", "-shm", "-journal")
# Subdirectories under the state dir that we own and should rmdir after
# their contents are wiped (otherwise the state dir's empty-prune check
# at the end fails and we leave behind dead skeleton dirs).
_OWNED_SUBDIRS = ("config.d", "memories", "uploads")


def _is_dir_link(path: Path) -> bool:
    """True when *path* redirects: a symlink or an NTFS junction.

    Both checks are needed. Windows tags junctions
    ``IO_REPARSE_TAG_MOUNT_POINT``, so ``is_symlink()`` — like ``lstat``
    + ``S_ISDIR`` — reports ``False`` for one while it stays
    directory-shaped. Unreadable counts as a redirect: every caller uses
    this to decide whether to *stop*, so the safe answer is "yes".
    """
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        return True


def _entry_present(path: Path) -> bool:
    """No-follow existence where only genuine absence counts as absent.

    ``os.path.lexists`` maps *every* ``lstat`` failure to False, which
    would make the staging loop silently skip an entry it planned to
    delete — the #1946 silent-leftover shape all over again, one layer
    down. Only ``ENOENT``/``ENOTDIR`` mean "nothing there"; any other
    failure answers True so the ``os.replace`` is attempted and a real
    problem surfaces through rollback + exit 2.
    """
    try:
        os.lstat(path)
    except OSError as exc:
        return exc.errno not in (errno.ENOENT, errno.ENOTDIR)
    return True


def _stageable_owned_entry(path: Path) -> bool:
    """Any *present* entry at an owned-subdir name is stageable.

    ``config.d`` / ``memories`` / ``uploads`` are names we own. Whatever
    occupies one is our leftover and is removed as a single entry-level
    ``os.replace`` (never a follow), so keep flags gate the *name*, not
    the shape, and a live link's target is untouched:

    - a real directory, or an empty owned skeleton;
    - a live dir link (whole-entry move, #1943) or dangling dir
      link/junction (#1946) — the target-follow ``is_dir()`` these used
      to need would raise ``EACCES`` for an unresolvable link and abort
      plan construction;
    - a plain regular file or a live *file* symlink squatting at the
      name (#1949) — ``is_dir()`` followed to a file → ``False`` and the
      old dangling classifier gated on ``is_symlink``, so both slipped
      through unstaged, leaving the state dir un-prunable.

    Presence is ``_entry_present``'s no-follow contract: only
    ENOENT/ENOTDIR decline to stage; an unreadable entry answers True so
    the move is attempted and a real failure surfaces via rollback +
    exit 2 instead of a silent leftover.
    """
    return _entry_present(path)


def _real_registry_dir(root: Path | None = None) -> Path | None:
    """The sentinel directory iff it is an actual directory.

    ``lstat`` semantics — a symlinked ``instances/`` is treated as
    absent here so the inventory and the prune below can never traverse
    or stage through it into unrelated files (the fail-closed refusal
    for that case comes from ``probe_all_for_uninstall`` returning
    ``UNTRUSTED``; this guard keeps the *listing* side inert too).

    Junctions must be refused by name: on Windows they redirect like a
    symlink while ``lstat`` still reports ``S_IFDIR``, so without the
    explicit check ``_collect_inventory`` would list the *target's*
    files, stage them with ``os.replace``, and delete them with the
    staging tree — data loss outside the registry, not a read-only leak.

    The *anchor* is checked as well, not just the final component: a
    junctioned runtime dir leaves an ordinary ``instances/`` inside the
    target, which passes every check made on the leaf alone.
    ``ensure_runtime_dir`` refuses that anchor too, but this path must
    not depend on something else having run first.
    """
    d = _instances_dir() if root is None else _instances_dir(root)
    if _is_dir_link(d.parent):
        return None
    try:
        st = os.stat(d, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode) or _is_dir_link(d):
        return None
    return d


def _inventory_runtime_roots() -> tuple[Path, ...]:
    """Return safe, existing canonical and transition roots for inventory.

    The registry and lifecycle gates own fail-closed diagnostics.  This helper
    is deliberately inert: it never creates a directory and never traverses a
    candidate that fails the runtime-dir trust policy.
    """
    try:
        canonical = runtime_dir()
        candidates = candidate_runtime_dirs()
    except OSError:
        return ()
    # Preserve the module-level path seams used by recovery tests and embedders.
    if not candidates or candidates[0] != canonical:
        candidates = [canonical]
    roots: list[Path] = []
    for candidate in candidates:
        try:
            if validate_runtime_dir(candidate):
                roots.append(candidate)
        except OSError:
            continue
    return tuple(dict.fromkeys(roots))


def _real_registry_dirs(roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """Return every real registry directory under known runtime roots."""
    canonical = runtime_dir()
    found: list[Path] = []
    for root in _inventory_runtime_roots() if roots is None else roots:
        directory = _real_registry_dir() if root == canonical else _real_registry_dir(root)
        if directory is not None:
            found.append(directory)
    return tuple(found)


def _registry_has_sentinels() -> bool:
    """True when the instance-registry sentinel directory has any entries.

    Sidecar-only leftovers return ``False`` (the sidecar lives outside
    the directory and is retained infrastructure, #1935).
    """
    for directory in _real_registry_dirs():
        try:
            if any(directory.iterdir()):
                return True
        except OSError:
            continue
    return False


def _sweep_stale_daemon_files(roots: Iterable[Path]) -> None:
    """Remove what dead shared daemons left in the runtime roots (#3381); never raises.

    Runs inside the exclusive lifecycle barrier. A daemon binds its socket only
    after it holds that barrier shared, so no socket here can be a live one:
    every ``daemon-<name>.sock`` socket is removed. A lifetime lock is removed
    only while this process holds its flock, so a daemon that took it and is
    now waiting for the barrier keeps it. A ``daemon-<name>.log`` is removed
    when no live lifetime lock of that name is observed: a daemon opens its
    log only once it holds the barrier, as it binds its socket. A daemon that
    takes its lifetime lock in this window and then fails on the barrier this
    command holds may lose its log. None of these files is store-scoped, so
    the store inventory never stages them.
    """
    if os.name == "nt":
        return
    from memtomem._daemon_paths import (
        lifetime_lock_path,
        name_from_lifetime_lock,
        name_from_log,
        name_from_socket,
    )
    from memtomem.cli._liveness import (
        UnsafeProbePathError,
        probe_pid_file,
        unlink_stale_pid_file_holding_barrier,
    )

    for root in roots:
        try:
            names = [entry.name for entry in os.scandir(root)]
        except OSError:
            continue
        for name in names:
            path = root / name
            try:
                if name_from_lifetime_lock(name) is not None:
                    unlink_stale_pid_file_holding_barrier(path)
                elif name_from_socket(name) is not None:
                    if stat.S_ISSOCK(os.lstat(path).st_mode):
                        os.unlink(path)
                elif (daemon := name_from_log(name)) is not None:
                    if (
                        stat.S_ISREG(os.lstat(path).st_mode)
                        and not probe_pid_file(lifetime_lock_path(root, daemon)).alive
                    ):
                        os.unlink(path)
            except (OSError, UnsafeProbePathError):
                continue


def _prune_if_empty(path: Path) -> bool:
    """``rmdir`` *path* when it is an existing, empty directory.

    Returns whether it was removed; never raises. The directory check,
    the emptiness listing, and the ``rmdir`` all sit inside one ``try``
    on purpose: these prunes run *after* the staging move, so the data is
    already out of the way and a directory that disappears underneath us
    (a concurrent cleanup, the volatile runtime dir, a racing second
    uninstall) must degrade to "not pruned" rather than raise and skip
    every prune that follows. Guarding only the ``rmdir`` — the shape
    this replaced — left the listing able to abort the sequence.

    Directory links are refused outright: ``is_dir()`` follows them, and
    while POSIX ``rmdir`` then fails with ``ENOTDIR``, Windows
    ``RemoveDirectoryW`` removes the reparse point and leaves the target,
    so an empty ``config.d`` or ``memories`` *link* would be deleted out
    from under ``--keep-config`` / ``--keep-data``. The check must come
    before the listing: below it, a link to a non-empty directory would
    refuse for the wrong reason and a link to an empty one would be
    pruned outright.
    """
    try:
        if _is_dir_link(path):
            return False
        if not path.is_dir() or any(path.iterdir()):
            return False
        path.rmdir()
        return True
    except OSError:
        return False


def _isatty() -> bool:
    """Indirection so tests can monkeypatch the TTY check.

    ``CliRunner`` substitutes its own ``sys.stdin`` (a ``StringIO``) whose
    ``isatty()`` returns ``False``, so a direct call inside the command
    can't be flipped from the test side without this seam.
    """
    return sys.stdin.isatty()


@dataclass(frozen=True)
class _Group:
    """One row in the printed inventory."""

    label: str
    paths: list[Path]
    bytes_total: int


@dataclass(frozen=True)
class _Inventory:
    """All deletable groups + the resolved state dir, in display order."""

    state_dir: Path
    db_path: Path
    runtime_roots: tuple[Path, ...]
    db_files: _Group
    config_files: _Group
    fragment_files: _Group
    backup_files: _Group
    memory_files: _Group
    upload_files: _Group
    other_files: _Group  # session, pid — always wiped unless --keep-config (no, see flag table)
    runtime_pid_files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class _External:
    path: Path
    reason: str


# ---- safe config load ----------------------------------------------------


class _StorePathRefused(Exception):
    """The configured ``sqlite_path`` does not name one file this command can find (#4014).

    ``kind`` says why, without the configured value: it can carry URI options
    or control characters.
    """

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


_FILE_URI = "file_uri"
_MEMORY = "memory"
_RELATIVE = "relative"
_UNEXPANDABLE = "unexpandable"
_NUL = "nul"
_DIRECTORY = "directory"


def _is_directory_target(path: Path) -> bool:
    """True when *path* is an existing directory, a link to one, or a junction."""
    try:
        if path.is_junction():
            return True
    except OSError:
        pass
    try:
        return stat.S_ISDIR(os.stat(path, follow_symlinks=True).st_mode)
    except OSError:
        return False


def _configured_db_path(configured: Path | str) -> Path:
    """The database file a loaded ``storage.sqlite_path`` names, or raise.

    A ``file:`` URI, ``:memory:``, a relative path, a path whose ``~user``
    cannot be expanded and an existing directory (or link/junction to one)
    are refused rather than replaced by the default store or deleted as a
    database: with a custom path configured the default store is not part of
    the inventory, so substituting it would make a store the config never
    selected deletable, and staging a directory as the database would
    ``rmtree`` its contents. Expansion happens here, outside the loader's
    ``except``, so a failure to expand is not taken for an unreadable config.
    """
    from memtomem._store_identity import is_file_uri_target

    text = str(configured)
    if "\x00" in text:
        # No file name holds one; every probe below would raise on it.
        raise _StorePathRefused(_NUL)
    if text == ":memory:":
        raise _StorePathRefused(_MEMORY)
    if is_file_uri_target(text):
        raise _StorePathRefused(_FILE_URI)
    try:
        expanded = Path(text).expanduser()
    except (RuntimeError, ValueError) as exc:
        # RuntimeError: an unknown ``~user``. ValueError: a name that cannot be
        # encoded for the lookup (``UnicodeEncodeError`` is one).
        raise _StorePathRefused(_UNEXPANDABLE) from exc
    # The backend checks the expanded spelling (``HOME=file:…`` + ``~/x.db``).
    if is_file_uri_target(expanded):
        raise _StorePathRefused(_FILE_URI)
    if not expanded.is_absolute():
        raise _StorePathRefused(_RELATIVE)
    if _is_directory_target(expanded):
        raise _StorePathRefused(_DIRECTORY)
    return expanded


def _load_config_safely() -> tuple[Path, str | None]:
    """Return ``(db_path, error_or_none)``.

    On any failure (malformed JSON, missing fields, permission error)
    falls back to the default DB path and returns the error message so
    the caller can surface it as a yellow warning. Uninstall is a
    recovery scenario — it must work when config is broken.

    A config that loads but whose ``storage.sqlite_path`` names no one file
    raises :class:`_StorePathRefused` instead (:func:`_configured_db_path`).
    """
    try:
        from memtomem.config import (
            Mem2MemConfig,
            dropped_store_variable,
            load_config_d,
            load_config_overrides,
            unknown_store_reasons,
        )

        cfg = Mem2MemConfig()
        # Before the files are applied; see ``dropped_store_variable``.
        dropped = dropped_store_variable(cfg)
        load_config_d(cfg, quiet=True)
        # migrate=False: uninstall only reads the db path — it must not run the
        # auto_discover migration, which would rewrite config.json (and create
        # the .config.json.lock sidecar) right before we delete it. Read-only
        # diagnostic surface, per feedback_doctor_no_migration_loader.
        load_config_overrides(cfg, migrate=False)
        configured = cfg.storage.sqlite_path
    except Exception as exc:  # broad: uninstall must never abort on config
        default_db = _DEFAULT_STATE_DIR / _DEFAULT_DB_NAME
        if _is_directory_target(default_db):
            raise _StorePathRefused(_DIRECTORY) from exc
        return default_db, f"{type(exc).__name__}: {exc}"
    try:
        # The loader reports a file it cannot use and goes on without it.
        reasons = unknown_store_reasons(cfg)
    except OSError as exc:
        # Outside the fallback above: the path that was read stays the one in use.
        reasons = [f"{type(exc).__name__}: {exc}"]
    if dropped is not None:
        reasons.insert(0, f"{dropped} is set, but the path in effect does not come from it")
    return _configured_db_path(configured), "; ".join(reasons) or None


def _refuse_store_path(kind: str) -> None:
    """Refusal lines for a ``sqlite_path`` that names no one file (#4014)."""
    what = {
        _FILE_URI: "is a `file:` URI, which memtomem does not open as a store",
        _MEMORY: "is `:memory:`, which names no file on disk",
        _RELATIVE: "is a relative path, so the file it names depends on the "
        "directory memtomem ran in",
        _UNEXPANDABLE: "cannot be expanded to a path",
        _NUL: "contains a NUL character, which no file name can hold",
        _DIRECTORY: "names a directory, not a database file",
    }[kind]
    click.secho(f"storage.sqlite_path {what}. Refusing to delete state.", fg="red")
    from memtomem.config import env_binding_owning

    binding = env_binding_owning("storage", "sqlite_path")
    if binding is not None:
        click.secho(
            f"  The value comes from the {binding.name} environment variable, "
            "which takes precedence over config.json.",
            fg="red",
        )
    # Only the absolute-path remedy: unsetting the value hands the setting to
    # whichever layer is next (config.json, config.d, the default), which may
    # be another store than the one meant.
    if kind == _MEMORY:
        click.secho(
            "  There is no configured database to remove. To remove a database with "
            "the rest of the state, set storage.sqlite_path to its absolute path "
            "(the default store is ~/.memtomem/memtomem.db) and rerun `mm uninstall`; "
            "otherwise remove the remaining state by hand.",
            fg="red",
        )
        return
    click.secho(
        "  Set it to the absolute path of the database it was meant to name (the "
        "default store is ~/.memtomem/memtomem.db), then rerun `mm uninstall`.",
        fg="red",
    )


# ---- server liveness + DB-lock probes -------------------------------------
#
# Liveness helpers live in ``memtomem.cli._liveness`` so ``mm upgrade`` can
# share them, and the ``BEGIN IMMEDIATE`` write-lock probe lives in
# ``memtomem.cli._db_lock`` so ``mm reset`` can share it (#1574 item 7).
# They're re-imported above as ``_check_server_liveness`` / ``_probe_pid_file``
# / ``_check_db_lock`` / ``_DbLockState`` to keep the existing test seams; the
# ``ServerState`` dataclass is consumed via duck-typing so no alias is needed.


# ---- inventory -----------------------------------------------------------


def _file_size(path: Path) -> int:
    # Bytes freed by deleting this path. Non-regular entries — a directory
    # (the substitute owned-subdir row, #1946, is only emitted when empty)
    # or a live link (we remove the link entry, never the target's bytes) —
    # free nothing, so they must not inflate "Total to delete". Every other
    # caller passes a regular file, so this only affects substitute rows.
    #
    # ``follow_symlinks=False`` (#1949): a live *file*-link squatting at an
    # owned name is staged as a substitute row, and following it would bill
    # the target's bytes to a deletion that only unlinks the link entry —
    # the target is never touched. ``S_ISLNK`` fails ``S_ISREG`` → 0, same
    # as the dir/dangling cases. Regular files are unaffected.
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return 0
    return st.st_size if stat.S_ISREG(st.st_mode) else 0


def _dir_total(path: Path) -> tuple[list[Path], int]:
    # ``is_dir()``/``is_file()`` follow links and propagate errors outside
    # their ignore-set (e.g. EACCES for an unresolvable link — at the top
    # level or nested anywhere ``rglob`` reaches) — an unlistable entry
    # contributes nothing rather than aborting the inventory. The listing
    # is display-only: owned dirs are staged as whole entries, so a
    # skipped nested link is still removed with its tree.
    def _is_listable_file(p: Path) -> bool:
        try:
            return p.is_file()
        except OSError:
            return False

    try:
        if not path.is_dir():
            return [], 0
    except OSError:
        return [], 0
    files = sorted(p for p in path.rglob("*") if _is_listable_file(p))
    return files, sum(_file_size(p) for p in files)


def _make_group(label: str, paths: Iterable[Path]) -> _Group:
    paths_list = sorted(paths)
    return _Group(label=label, paths=paths_list, bytes_total=sum(_file_size(p) for p in paths_list))


def _collect_inventory(db_path: Path) -> _Inventory:
    state_dir = _DEFAULT_STATE_DIR
    runtime_roots = _inventory_runtime_roots()

    # Database + WAL/SHM/journal siblings (handles custom storage path).
    db_paths: list[Path] = []
    for suffix in _DB_SIBLING_SUFFIXES:
        candidate = db_path.with_name(db_path.name + suffix) if suffix else db_path
        if _entry_present(candidate):
            db_paths.append(candidate)

    # Per-install provenance HMAC key sidecar (ADR-0006 Axis F.3). It is a
    # persistent secret derived from the DB stem (``<db-stem>.provenance_key``),
    # not a ``<db-name><suffix>`` sibling, so the loop above misses it. Group it
    # with the database so ``keep_data=False`` wipes it — otherwise a reinstall
    # at the same path reuses the old key and keeps trusting prior self-export
    # markers (handles custom storage paths via ``key_path_for_db``).
    from memtomem import provenance

    key_path = provenance.key_path_for_db(db_path)
    if _entry_present(key_path):
        db_paths.append(key_path)

    # ``mm reset --backup`` snapshots (``<db-name>.pre-reset-<ts>.bak``,
    # #1574 item 7). Like the provenance key they are DB-stem siblings the
    # suffix loop above misses; group them with the database so they're
    # data-gated (``--keep-data`` preserves, default wipes) and don't
    # silently survive uninstall keeping the state dir non-empty.
    #
    # #1949: on py3.12 ``Path.glob`` pre-checks ``is_dir()`` on the parent,
    # which raises (not returns empty) when the db dir is linked through an
    # unsearchable ancestor — wrap so a custom storage path can't crash the
    # inventory. A dangling ``.bak`` link is still listed by name (glob does
    # not stat matches) and flows into staging like any other entry.
    try:
        db_paths.extend(sorted(db_path.parent.glob(db_path.name + ".pre-reset-*.bak")))
    except OSError:
        pass

    config_json = state_dir / "config.json"
    config_files = [config_json] if _entry_present(config_json) else []

    # An owned-subdir entry that stages but lists no files must still show
    # a row, or the inventory prints "(nothing found)" and the user is then
    # asked to confirm — and afterwards sees "Removed:" — for state the
    # report just denied existed. Fileless-but-stageable shapes: a dangling
    # link (``_dir_total`` no-ops, target gone), an empty owned directory,
    # a live link to an empty target, and a squatter — a plain regular file
    # or a live *file* symlink at the name (#1949), which ``_dir_total``
    # lists no files for (``is_dir()`` follows to a non-dir → 0). Substitute
    # the entry itself so the report, the byte total, and the keep-flag
    # gating all see it (#1946). ``_file_size`` is no-follow: a dangling or
    # file link reads 0 B; a real/live dir reads its own inode size.
    def _owned_group(subdir: Path) -> list[Path]:
        files, _ = _dir_total(subdir)
        if not files and _stageable_owned_entry(subdir):
            return [subdir]
        return files

    fragment_dir = state_dir / "config.d"
    fragments = _owned_group(fragment_dir)

    # #1949: same py3.12 glob-raises-on-unsearchable-parent guard as the
    # pre-reset snapshots above; gate on the no-follow ``_entry_present`` so
    # a dangling/unresolvable state-dir link routes to the slow path instead
    # of crashing here.
    backups: list[Path] = []
    if _entry_present(state_dir):
        try:
            backups = sorted(state_dir.glob("config.json.bak-*"))
        except OSError:
            pass

    memory_dir = state_dir / "memories"
    memories = _owned_group(memory_dir)

    upload_dir = state_dir / "uploads"
    uploads = _owned_group(upload_dir)

    other: list[Path] = []
    # ``.config.json.lock`` is the sidecar lock for config.json read-modify-write
    # (issue #1567). ``_file_lock`` creates it on first write and never unlinks it
    # (deleting it would reintroduce the os.replace inode race for a waiting
    # writer), so it persists in state_dir and must be cleaned here or it would
    # keep the directory non-empty after uninstall.
    for name in (".current_session", ".server.pid", ".config.json.lock", "setup.json"):
        candidate = state_dir / name
        if _entry_present(candidate):
            other.append(candidate)
    # Runtime pid files live outside state_dir (#412). Include them under the
    # stable anchor and every safe transition root that this caller can derive.
    # Include
    # only the ones attributable to *this* store — the store-scoped
    # ``server-<digest>.pid`` and the transitional bare ``server.pid``
    # (#1990) — in the transient "other" group so they're cleaned with
    # the legacy ``.server.pid``. Foreign ``server-*.pid`` files belong
    # to other stores' servers (possibly live) and are deliberately left
    # alone; ``_prune_if_empty`` keeps the runtime dir while they remain.
    # A crashed foreign server can leave its stale file behind — bounded
    # to one per store, and kernel-cleaned where the runtime dir is the
    # XDG tmpfs.
    runtime_pids: list[Path] = []
    scoped_name = server_pid_path(db_path).name
    bare_name = server_pid_path().name
    for root in runtime_roots:
        for runtime_pid in dict.fromkeys((root / scoped_name, root / bare_name)):
            if _entry_present(runtime_pid):
                other.append(runtime_pid)
                runtime_pids.append(runtime_pid)
    # #1935: instance-registry sentinels are transient runtime files like
    # the pid files above; the refusal gate guarantees none of them is
    # live by the time staging runs. The two lock files outside that
    # directory — the mutation sidecar ``instances.registry.lock`` and the
    # ``lifecycle.lock`` barrier this very command is holding (#1936) — are
    # deliberately absent: retained infrastructure, see module docstring.
    # Inventorying the barrier would also mean staging a file with an open
    # handle, which Windows refuses outright.
    for reg_dir in _real_registry_dirs(runtime_roots):
        try:
            other.extend(sorted(p for p in reg_dir.iterdir() if p.is_file()))
        except OSError:
            pass

    return _Inventory(
        state_dir=state_dir,
        db_path=db_path,
        runtime_roots=runtime_roots,
        db_files=_make_group("Database", db_paths),
        config_files=_make_group("Config", config_files),
        fragment_files=_make_group("Fragments", fragments),
        backup_files=_make_group("Backups", backups),
        memory_files=_make_group("Memories", memories),
        upload_files=_make_group("Uploads", uploads),
        other_files=_make_group("Other", other),
        runtime_pid_files=tuple(runtime_pids),
    )


# ---- external integrations ----------------------------------------------


def _antigravity_vscode_mcp(home: Path) -> Path:
    # The VS Code-side integrations inside Antigravity keep their servers under
    # ``servers`` (VS Code's MCP schema), not ``mcpServers``.
    return home / "Library" / "Application Support" / "Antigravity" / "User" / "mcp.json"


def _external_candidates(home: Path) -> list[Path]:
    """User-level config files that may carry a memtomem MCP entry.

    Covers every location ``context.runtime_registry`` probes (pinned by a
    parity test) plus files only uninstall reports: other editors and the
    legacy Kimi and Antigravity CLI files a user may have left behind.
    """
    from memtomem.context._kimi_home import (
        KIMI_CODE_DIRNAME,
        KIMI_LEGACY_DIRNAME,
        kimi_code_home,
        kimi_legacy_home,
    )

    candidates: list[Path] = [
        home / ".claude.json",
        home / ".codex" / "config.toml",
        home / ".cursor" / "mcp.json",
        home / ".codeium" / "windsurf" / "mcp_config.json",
        home / ".gemini" / "settings.json",
        home / KIMI_CODE_DIRNAME / "mcp.json",
        home / KIMI_LEGACY_DIRNAME / "mcp.json",
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
        # Antigravity: the CLI's current file, the older CLI file agy no longer
        # reads, the IDE's built-in agent, and its VS Code-side integrations.
        home / ".gemini" / "config" / "mcp_config.json",
        home / ".gemini" / "antigravity-cli" / "mcp_config.json",
        home / ".gemini" / "antigravity" / "mcp_config.json",
        _antigravity_vscode_mcp(home),
    ]
    for kimi_mcp in (kimi_legacy_home(home) / "mcp.json", kimi_code_home(home) / "mcp.json"):
        if kimi_mcp not in candidates:
            candidates.append(kimi_mcp)
    return candidates


def _probe_external_integrations() -> list[_External]:
    home = Path.home()
    candidates = _external_candidates(home)
    servers_key_files = {_antigravity_vscode_mcp(home)}

    # #1949: no ``exists()`` precheck here or in the loop below — on py3.12
    # it raises (not returns False) for a candidate linked through an
    # unsearchable directory, and this probe is report-only. Append the
    # project-local path unconditionally; the ``read_text`` OSError guard
    # already skips every absent/unreadable shape (dangling → ENOENT,
    # unresolvable → EACCES, directory → EISDIR).
    candidates.append(Path.cwd() / ".mcp.json")

    found: list[_External] = []
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        # ── parsed mcpServers.memtomem key check ──────────────────────────
        # JSON files: check ``mcpServers.memtomem`` via json.loads
        #   (``servers.memtomem`` for the Antigravity VS Code-side file only).
        # Codex TOML: check ``mcp_servers.memtomem`` via tomllib (TOML uses
        #   snake_case dotted keys resolved to nested dicts by tomllib).
        # Unparseable files are silently skipped — uninstall is a recovery
        #   path and must not crash on malformed configs.
        suffix = path.suffix.lower()
        matched = False

        if suffix == ".json":
            key = "servers" if path in servers_key_files else "mcpServers"
            try:
                data = json.loads(text)
            except (json.JSONDecodeError, TypeError):
                pass
            else:
                if isinstance(data, dict) and isinstance(data.get(key), dict):
                    if "memtomem" in data[key]:
                        matched = True
        elif suffix == ".toml":
            try:
                data = tomllib.loads(text)
            except (tomllib.TOMLDecodeError, TypeError, ValueError):
                pass
            else:
                # tomllib resolves TOML dotted keys into nested dicts, e.g.
                # ``[mcp_servers.memtomem]`` becomes ``{"mcp_servers": {"memtomem": {...}}}``
                # and ``[mcp_servers]`` with ``memtomem = {...}`` also nests.
                if isinstance(data, dict) and isinstance(data.get("mcp_servers"), dict):
                    if "memtomem" in data["mcp_servers"]:
                        matched = True

        if matched:
            found.append(_External(path=path, reason="contains memtomem MCP entry"))
    return found


# ---- binary uninstall hint ----------------------------------------------


def _binary_uninstall_hint(profile: RuntimeProfile) -> tuple[str, list[str]]:
    """Return ``(label, command_lines)`` for the detected install context."""
    origin = profile.mm_binary_origin
    if origin == "uv-tool":
        return "uv-tool (global)", ["uv tool uninstall memtomem"]
    if origin == "uvx":
        return (
            "uvx (ephemeral — auto-cleaned on process exit)",
            ["No binary uninstall needed for the uvx caller."],
        )
    if origin == "venv-relative" and profile.workspace_venv_path is not None:
        # ``venv-relative`` means the running interpreter is the one of the
        # environment uv uses for the workspace, so name that interpreter: a
        # bare ``uv pip uninstall`` picks whichever environment is active or
        # nearest. No ``rm -rf`` of the environment: at a workspace root it
        # serves every member, and ``UV_PROJECT_ENVIRONMENT`` can put it
        # anywhere.
        return (
            f"workspace venv ({scrub_text(str(profile.workspace_venv_path))})",
            [f"uv pip uninstall --python {_hint_quote(profile.runtime_interpreter)} memtomem"],
        )
    if origin == "system":
        return (
            f"system Python ({profile.runtime_interpreter})",
            [
                "pip uninstall memtomem",
                "  # or: pipx uninstall memtomem",
                "  # (sudo may be required if the interpreter is system-owned)",
            ],
        )
    # unknown
    return (
        "unknown — could not classify install context",
        [
            "Check `which mm` and use the matching uninstall command:",
            "  uv tool uninstall memtomem      # if uv tool",
            "  pipx uninstall memtomem         # if pipx",
            "  pip uninstall memtomem          # if pip into a venv",
        ],
    )


# ---- printing -----------------------------------------------------------


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n} GB"


def _format_path(p: Path) -> str:
    home = str(Path.home())
    s = str(p)
    return s.replace(home, "~", 1) if s.startswith(home) else s


def _echo_daemon_hint() -> None:
    """Name the running shared daemons and their stop command under a refusal (#3381)."""
    hint = _running_daemons_hint()
    if hint is not None:
        click.secho(f"  {hint}", fg="red")


def _refuse_untrusted_registry(
    untrusted_path: Path | None,
    kind: Literal["redirected", "unprobeable"] | None = None,
    detail: str | None = None,
) -> None:
    """Refusal lines for an untrusted registry path (#1942, #1938, #1948).

    Deliberately distinct from the UNKNOWN wording: "retry in a moment"
    is correct for a transient probe failure and provably wrong here —
    nothing changes until the named path is removed or repaired. Path
    text is printed verbatim by design: this is the CLI surface, where
    the canonical-path redaction rule (#1385, #1550) does not apply.

    ``kind`` selects the first line. ``"redirected"`` (default) — the
    path is a symlink / junction / non-directory that redirects probing.
    ``"unprobeable"`` (#1938) — a *real* path the probe cannot read
    through: a stray subdirectory entry, a permission-denied entry, or
    an ``instances/`` that cannot be listed.

    ``detail`` — present only for a runtime-dir refusal (always the
    ``"redirected"`` kind) — is the exact ``ensure_runtime_dir`` message:
    the specific cause (wrong owner, unsafe mode) and its removal hint,
    which the generic sentence cannot name. Printed after it, verbatim
    for the same reason; the message carries its own actionable
    remediation (#1948, #1870). The shared second line is identical for
    both kinds so the flavors cannot drift.
    """
    where = _format_path(untrusted_path) if untrusted_path is not None else "its path"
    if kind == "unprobeable":
        click.secho(
            f"The instance registry cannot be trusted: {where} cannot be "
            "probed — it is a stray subdirectory, link, or permission-denied "
            "path in the sentinel registry. Refusing to delete state — "
            "liveness cannot be judged while any part of the registry is "
            "unreadable.",
            fg="red",
        )
    else:
        click.secho(
            f"The instance registry cannot be trusted: {where} is a symlink, "
            "junction, or otherwise not a private real directory. Refusing to "
            "delete state — liveness cannot be judged through a redirected path.",
            fg="red",
        )
    if detail:
        click.secho(f"  Cause: {detail}", fg="red")
    click.secho(
        "  Remove or repair that path, then retry — retrying without fixing "
        "it cannot succeed. --force does not override this check.",
        fg="red",
    )


def _refuse_unknown_registry() -> None:
    """Refusal lines for a probe that could not complete (transient).

    "Retry in a moment" is the correct remediation here and only here —
    both refusal gates share this wording so the transient and the
    persistent (:func:`_refuse_untrusted_registry`) causes cannot drift
    into each other's advice (#1942).
    """
    click.secho(
        "Could not determine whether a memtomem-server instance is "
        "still running (instance-registry probe did not complete). "
        "Refusing to delete state.",
        fg="red",
    )
    click.secho(
        "  Retry in a moment. --force does not override this check.",
        fg="red",
    )


def _refuse_unverifiable_liveness(server: ServerState, *, is_windows: bool) -> None:
    """Refusal lines when the server liveness probe could not run (#1949).

    Distinct from every other liveness message on purpose: ``alive=True``
    with ``probe_error`` set is a fail-closed *assumption*, not an observed
    flock, so the "Server still running (… flock is held by an active
    writer …)" wording would assert evidence the probe never had. Name the
    unreadable path and the failure instead. The cause is persistent
    (a broken/permission-denied path), so — unlike the transient registry
    UNKNOWN case — "retry" is not the remedy; repairing the path is.

    ``--force`` keeps exactly its existing heuristic authority: on POSIX it
    overrides this (the caller gates on ``not force``), so the hint offers
    it; on Windows it cannot (#730), so it is not advertised.
    """
    where = _format_path(server.pid_file) if server.pid_file is not None else "the pid file"
    click.secho(
        "Cannot verify whether a memtomem server is running: probing "
        f"{where} failed ({server.probe_error}). Refusing to delete state.",
        fg="red",
    )
    if is_windows:
        click.secho("  Repair or remove that path, then retry.", fg="red")
    else:
        click.secho(
            "  Repair or remove that path (inspect it and its parent "
            "directories with `ls -l`), then retry — or pass --force if you "
            "are sure no server is running.",
            fg="red",
        )


def _print_group(group: _Group) -> None:
    if not group.paths:
        return
    if len(group.paths) <= 3:
        for path in group.paths:
            click.echo(
                f"  {group.label:<11}  {_format_path(path):<54}  {_human_size(_file_size(path))}"
            )
    else:
        click.echo(
            f"  {group.label:<11}  {_format_path(group.paths[0].parent) + '/'}"
            f" ({len(group.paths)} files)  {_human_size(group.bytes_total)}"
        )


def _print_inventory(inv: _Inventory, *, keep_config: bool, keep_data: bool) -> None:
    """Print the grouped inventory + the "Total to delete" line.

    Returns nothing: the "anything to delete?" decision is made on the
    stage plan (``_entry_present`` over ``_build_stage_plan``), not on a
    byte total — a dangling link or empty owned dir frees zero bytes yet
    is deletable (#1946). Don't re-add a byte return and gate on it.
    """
    click.echo("memtomem state inventory:")
    if inv.db_path.parent != _DEFAULT_STATE_DIR:
        click.echo(f"  (custom storage path: {_format_path(inv.db_path.parent)})")

    will_delete_total = 0

    def emit(group: _Group, will_delete: bool) -> None:
        nonlocal will_delete_total
        if not group.paths:
            return
        _print_group(group)
        if will_delete:
            will_delete_total += group.bytes_total

    emit(inv.db_files, not keep_data)
    emit(inv.config_files, not keep_config)
    emit(inv.fragment_files, not keep_config)
    emit(inv.backup_files, not keep_config)
    emit(inv.memory_files, not keep_data)
    emit(inv.upload_files, True)
    emit(inv.other_files, True)

    has_any = any(
        g.paths
        for g in (
            inv.db_files,
            inv.config_files,
            inv.fragment_files,
            inv.backup_files,
            inv.memory_files,
            inv.upload_files,
            inv.other_files,
        )
    )
    if not has_any:
        click.echo("  (nothing found)")
    else:
        click.echo(f"\nTotal to delete: ~{_human_size(will_delete_total)}")


def _print_externals(externals: list[_External]) -> None:
    if not externals:
        return
    click.echo("\nExternal integrations (NOT touched — clean up manually if desired):")
    for ext in externals:
        click.echo(f"  {_format_path(ext.path):<54} {ext.reason}")


def _print_binary_hint(label: str, lines: list[str]) -> None:
    click.echo(f"\nBinary install detected: {label}")
    click.echo("After this completes, also run:")
    for line in lines:
        click.echo(f"  {line}")


# ---- transactional staging ----------------------------------------------
#
# The wipe is staged-then-finalized so a mid-run failure can't leave the
# user's state dir half-gone (#757). Every to-be-deleted path is moved
# via ``os.replace`` into a sibling ``.uninstall-staging-<pid>/`` dir
# under its anchor (``state_dir`` / custom DB dir / runtime dir);
# ``rename(2)`` is atomic on the same FS so each move either completes
# or doesn't. Any failure rolls back the moves done so far, restoring
# the original layout. After every group is staged, ``shutil.rmtree``
# wipes the staging dirs — failures there leave only orphan staging
# trash, not user-visible data.


_STAGING_PREFIX = ".uninstall-staging-"


@dataclass(frozen=True)
class _StagedMove:
    """A single original→staging move recorded for rollback."""

    original: Path
    staged: Path


class _UninstallStagingError(Exception):
    """A stage move failed; rollback was attempted.

    ``rollback_errors`` is empty when rollback fully restored the
    original layout. When non-empty, the user is left with files split
    between original locations and staging — ``staging_roots`` lists
    the dirs they need to inspect to recover.
    """

    def __init__(
        self,
        failing_path: Path,
        original: BaseException,
        rollback_errors: list[tuple[Path, BaseException]],
        staging_roots: list[Path],
    ) -> None:
        super().__init__(f"failed at {failing_path}: {original}")
        self.failing_path = failing_path
        self.original = original
        self.rollback_errors = rollback_errors
        self.staging_roots = staging_roots


class _UninstallCrossFsError(Exception):
    """Layout spans filesystems — atomic staging via ``os.replace`` not
    possible (raises ``EXDEV``). Surfaced as a clean refusal rather
    than a fall-back to copy+delete: the whole point of staging is
    atomicity, and copy+delete would just reintroduce the half-state
    risk this module is designed to eliminate."""

    def __init__(self, src: Path, anchor: Path) -> None:
        super().__init__(f"cross-FS: {src} not on same FS as {anchor}")
        self.src = src
        self.anchor = anchor


def _build_stage_plan(
    inv: _Inventory, *, keep_config: bool, keep_data: bool
) -> list[tuple[str, list[Path]]]:
    """Return ordered ``[(group_label, paths_to_stage), ...]``.

    Owned subdirs (``config.d``, ``memories``, ``uploads``) move as
    whole directories — one ``rename`` instead of N — which is also
    why ``_OWNED_SUBDIRS`` no longer needs a post-deletion empty-prune
    pass for the no-keep-flag path. A dangling owned-subdir link is
    planned the same way (the entry moves, #1946), under the same
    keep-flag gates, so ``--keep-config`` / ``--keep-data`` retain it.
    """
    state_dir = _DEFAULT_STATE_DIR
    plan: list[tuple[str, list[Path]]] = []

    plan.append(("session/pid", list(inv.other_files.paths)))

    if not keep_config:
        fragment_dir = state_dir / "config.d"
        if _stageable_owned_entry(fragment_dir):
            plan.append(("fragments", [fragment_dir]))
        plan.append(("backups", list(inv.backup_files.paths)))
        plan.append(("config.json", list(inv.config_files.paths)))

    if not keep_data:
        memory_dir = state_dir / "memories"
        if _stageable_owned_entry(memory_dir):
            plan.append(("memories", [memory_dir]))

    upload_dir = state_dir / "uploads"
    if _stageable_owned_entry(upload_dir):
        plan.append(("uploads", [upload_dir]))

    if not keep_data:
        plan.append(("database", list(inv.db_files.paths)))

    return plan


def _stage_inventory(
    inv: _Inventory, *, keep_config: bool, keep_data: bool
) -> tuple[list[Path], list[str]]:
    """Atomically move every to-be-deleted path into a staging sibling.

    Returns ``(staging_roots, completed_labels)`` so the caller can
    finalize via ``shutil.rmtree`` per root and report what was wiped.
    On any failure, rolls back and raises ``_UninstallStagingError``;
    on cross-FS layout, raises ``_UninstallCrossFsError`` instead.
    """
    state_dir = _DEFAULT_STATE_DIR
    custom_db_dir = inv.db_path.parent if inv.db_path.parent != state_dir else None
    runtime_roots = inv.runtime_roots

    staging_name = f"{_STAGING_PREFIX}{os.getpid()}"
    plan = _build_stage_plan(inv, keep_config=keep_config, keep_data=keep_data)
    # Runtime pid files (``server-<digest>.pid`` and ``server.pid``) are
    # deleted under their own flock in ``_delete_inventory`` rather than
    # staged with an unlocked ``os.replace`` (#3422).
    runtime_pid_set = set(inv.runtime_pid_files)

    def _anchor_for(path: Path) -> Path:
        for anchor in (state_dir, custom_db_dir, *runtime_roots):
            if anchor is None:
                continue
            try:
                path.relative_to(anchor)
                return anchor
            except ValueError:
                continue
        raise ValueError(f"unanchored path: {path}")

    # Cross-FS pre-check. ``os.replace`` raises ``EXDEV`` for cross-FS,
    # so a same-``st_dev`` probe upfront keeps us from staging half the
    # plan before the doomed move surfaces. The late-detection branch
    # below still catches anything the pre-check misses (stat race,
    # transient FS errors, etc.).
    #
    # No-follow on the source: ``os.replace`` moves the *entry*, which
    # lives on the anchor's filesystem even when it is a link pointing at
    # another volume. Following it here reports the target's device and
    # refuses a move that would have worked. The existence gate must be
    # no-follow too: a dangling link is a plannable entry (#1946) that
    # ``exists()`` would misread as absent.
    for _, paths in plan:
        for src in paths:
            if src in runtime_pid_set or not _entry_present(src):
                continue
            try:
                anchor = _anchor_for(src)
            except ValueError:
                continue
            try:
                if os.stat(src, follow_symlinks=False).st_dev != anchor.stat().st_dev:
                    raise _UninstallCrossFsError(src=src, anchor=anchor)
            except OSError:
                # Stat failure: defer to ``os.replace``'s own diagnostics.
                continue

    roots: dict[Path, Path] = {}
    moves: list[_StagedMove] = []
    # Intermediate directories *we* created inside a staging root to hold a
    # move. Recorded rather than rediscovered: cleanup must never walk the
    # staged tree, which is user data (see ``_rollback``).
    scaffold: set[Path] = set()

    def _record_scaffold(leaf: Path, root: Path) -> None:
        """Record *leaf* and its ancestors below *root* as ours to prune.

        Call this *before* the ``mkdir``: ``parents=True`` can create
        part of the chain and then raise, and a directory we made but
        never recorded is one cleanup would leave behind. Recording a
        path that never gets created costs nothing — ``_prune_if_empty``
        no-ops on a missing one.
        """
        p = leaf
        while p != root and root in p.parents:
            scaffold.add(p)
            p = p.parent

    def _staging_root_for(anchor: Path) -> Path:
        if anchor not in roots:
            root = anchor / staging_name
            # exist_ok=False — the pid-suffixed name is per-process, so
            # collision means somebody else parked a directory with our
            # exact name and we should refuse rather than scribble in it.
            root.mkdir(parents=True, exist_ok=False)
            roots[anchor] = root
        return roots[anchor]

    def _rollback() -> list[tuple[Path, BaseException]]:
        errors: list[tuple[Path, BaseException]] = []
        for move in reversed(moves):
            try:
                os.replace(move.staged, move.original)
            except OSError as exc:
                errors.append((move.staged, exc))
        # Best-effort cleanup of the staging scaffold. If rollback
        # partially failed, the not-rolled-back content survives — and
        # the user is told the staging root path so they can recover.
        #
        # Only directories we created are considered, deepest first.
        # Walking the tree instead (``root.rglob("*")``) would inspect
        # the survivor, which is user data: ``rglob`` descends through
        # ``Path.walk``, whose ``is_dir(follow_symlinks=False)`` is True
        # for an NTFS junction, so on Windows the walk enters a staged
        # junction and prunes empty directories *inside its target* —
        # outside the staging tree entirely. A per-entry link check
        # cannot fix that: by then the traversal has already crossed.
        for path in sorted(scaffold, key=lambda p: len(p.parts), reverse=True):
            _prune_if_empty(path)
        for root in list(roots.values()):
            _prune_if_empty(root)
        return errors

    completed_labels: list[str] = []
    for label, paths in plan:
        any_staged = False
        for src in paths:
            if src in runtime_pid_set:
                continue
            # No-follow, like the pre-check above: a dangling link must
            # reach the ``os.replace`` that removes its entry (#1946).
            if not _entry_present(src):
                continue
            try:
                anchor = _anchor_for(src)
                staging_root = _staging_root_for(anchor)
                rel = src.relative_to(anchor)
                dst = staging_root / rel
                _record_scaffold(dst.parent, staging_root)
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)
            except OSError as exc:
                rollback_errors = _rollback()
                if isinstance(exc, OSError) and exc.errno == errno.EXDEV:
                    # Late-detected cross-FS — surface the dedicated
                    # error so the user gets the layout-specific message
                    # instead of a generic stage-failed report.
                    raise _UninstallCrossFsError(src=src, anchor=anchor) from exc
                raise _UninstallStagingError(
                    failing_path=src,
                    original=exc,
                    rollback_errors=rollback_errors,
                    staging_roots=list(roots.values()),
                ) from exc
            except ValueError as exc:
                rollback_errors = _rollback()
                raise _UninstallStagingError(
                    failing_path=src,
                    original=exc,
                    rollback_errors=rollback_errors,
                    staging_roots=list(roots.values()),
                ) from exc
            moves.append(_StagedMove(original=src, staged=dst))
            any_staged = True
        if any_staged:
            completed_labels.append(label)

    return list(roots.values()), completed_labels


def _delete_runtime_pid_files(runtime_pid_files: Iterable[Path], completed: list[str]) -> None:
    """Remove stale runtime pid files under their own lock while the barrier is held (#3422).

    A server takes its store pid lock before acquiring the lifecycle barrier, so
    one starting between the final liveness probe and deletion can already hold
    ``server-<digest>.pid`` or ``server.pid``. Using the lock-then-delete rule
    keeps a held file in place and reports it instead of moving its pathname
    out from under the live flock.
    """
    removed_any = False
    for pid_file in runtime_pid_files:
        try:
            outcome = _unlink_stale_pid_file_holding_barrier(pid_file)
        except (OSError, _UnsafeProbePathError) as exc:
            click.secho(
                f"  Warning: could not remove runtime pid file "
                f"{scrub_text(_format_path(pid_file))}: {exc}.",
                fg="yellow",
            )
            continue
        if outcome == "removed":
            removed_any = True
        elif outcome == "held":
            click.secho(
                f"  Warning: left runtime pid file {scrub_text(_format_path(pid_file))} "
                "in place — its lock is held by a running process.",
                fg="yellow",
            )
        elif outcome == "replaced" and _entry_present(pid_file):
            click.secho(
                f"  Warning: left runtime pid file {scrub_text(_format_path(pid_file))} "
                "in place — it was replaced before deletion.",
                fg="yellow",
            )
    if removed_any and "session/pid" not in completed:
        completed.insert(0, "session/pid")


def _delete_inventory(inv: _Inventory, *, keep_config: bool, keep_data: bool) -> str:
    """Stage every to-be-deleted path, then ``rmtree`` the staging dirs.

    The stage step is the atomic point — either every path is moved
    out of its original location, or none are. The ``rmtree`` step
    only operates on the staging dirs, so a failure there is benign
    leftover trash (warned, not failed) rather than user-visible
    half-state.
    """
    staging_roots, completed = _stage_inventory(inv, keep_config=keep_config, keep_data=keep_data)

    for root in staging_roots:
        # #1949: ``_entry_present`` (no-follow) not ``root.exists()`` — this
        # runs *after* the atomic stage moved user data into ``root``, so a
        # py3.12 ``exists()`` that raises (anchor turned unsearchable) would
        # escape as a traceback with the data hidden in staging and no
        # summary. A genuinely-absent root (ENOENT) is still skipped; an
        # unreadable one falls through to ``rmtree``, whose ``OSError`` guard
        # turns it into the "could not remove staging dir" warning below.
        if not _entry_present(root):
            continue
        try:
            shutil.rmtree(root)
        except OSError as exc:
            click.secho(
                f"  Warning: could not remove staging dir {_format_path(root)}: {exc}. "
                "Original data is already moved out of the way; you may delete the "
                "staging dir manually.",
                fg="yellow",
            )

    _delete_runtime_pid_files(inv.runtime_pid_files, completed)

    # Owned-subdir prune. Everything not under a keep flag is whole-dir
    # staged (empty or not) and already gone via the rmtree above, so this
    # loop is a backstop for a stray empty skeleton. It must honor the keep
    # flags: an empty ``config.d`` under ``--keep-config`` (or ``memories``
    # under ``--keep-data``) is retained state — the inventory shows it as a
    # kept 0 B row, so pruning it here would delete what the report just
    # said we're keeping. ``uploads`` has no keep flag, so it always prunes.
    _owned_kept = {"config.d": keep_config, "memories": keep_data, "uploads": False}
    for subdir in _OWNED_SUBDIRS:
        if _owned_kept.get(subdir, False):
            continue
        _prune_if_empty(_DEFAULT_STATE_DIR / subdir)

    if inv.db_path.parent == _DEFAULT_STATE_DIR and _prune_if_empty(_DEFAULT_STATE_DIR):
        completed.append("state dir")

    # #1935: prune the sentinel directory once its contents are staged
    # away. The runtime-dir prune below then no-ops: the retained
    # ``instances.registry.lock`` sidecar and the ``lifecycle.lock``
    # barrier still held by this command (#1936) both keep it non-empty.
    # Expected — the runtime dir is volatile and self-cleans.
    # ``_real_registry_dir`` already refuses a symlinked ``instances/``;
    # ``_prune_if_empty`` is what keeps every prune here off directory
    # links in general.
    for reg_dir in _real_registry_dirs(inv.runtime_roots):
        _prune_if_empty(reg_dir)

    # #2230: startup presence markers are deliberately *not* inventoried or
    # staged. A handshake-only server that is still running holds its
    # marker's flock, and this command does not refuse on that evidence — so
    # staging one would unregister a live process, and on Windows would fail
    # on the open handle. Sweep only what its owner can no longer remove,
    # then prune the directory when nothing live is left in it.
    # Pruning happens inside the sweep, under the registry's mutation lock:
    # an unlocked ``rmdir`` here could land between a starting server's
    # ``mkdir`` and the marker it is about to open inside that same lock.
    _sweep_stale_presence()
    _sweep_stale_daemon_files(inv.runtime_roots)

    for root in inv.runtime_roots:
        _prune_if_empty(root)

    return ", ".join(completed) if completed else "nothing"


# ---- click command ------------------------------------------------------


@click.command("uninstall")
@click.option("--keep-config", is_flag=True, help="Preserve config.json + config.d/* + backups.")
@click.option("--keep-data", is_flag=True, help="Preserve the SQLite DB and ~/.memtomem/memories/.")
@click.option(
    "--force",
    is_flag=True,
    help="Bypass the stale-pid/db-lock safety heuristics (use only if you know "
    "the pid is stale). Does NOT override instance-registry evidence of a "
    "live server — that check is positive liveness, not a heuristic.",
)
@click.option("-y", "--yes", is_flag=True, help="Skip the confirmation prompt.")
def uninstall(keep_config: bool, keep_data: bool, force: bool, yes: bool) -> None:
    """Remove memtomem user state. The binary itself stays — use your package
    manager to uninstall it (the command is printed at the end for your
    install context).
    """
    try:
        db_path, config_error = _load_config_safely()
    except _StorePathRefused as refused:
        # Before every probe and the empty-state fast path: each of them
        # would open or test the name in this command's working directory.
        _refuse_store_path(refused.kind)
        sys.exit(2)
    profile = _runtime_profile()
    state_dir = _DEFAULT_STATE_DIR

    server = _check_server_liveness(db_path)
    db_lock = _check_db_lock(db_path)
    registry_state = _probe_registry_liveness()

    # Empty-state fast path. Leftover registry *sentinels* count as state
    # (#1935 — they must be inventoried and offered for deletion); the
    # retained registry sidecar alone does not, so a post-uninstall rerun
    # with only ``instances.registry.lock`` remaining still lands here.
    # Gated on a clean probe: with an UNKNOWN/UNTRUSTED registry,
    # ``_registry_has_sentinels`` answers False because it cannot *see*
    # the registry, not because the registry is empty — "No state" would
    # silently bypass the refusal (and its remediation) below (#1942).
    #
    # #1949: ``_entry_present`` (no-follow) not ``exists()`` — "No memtomem
    # state" may only be claimed on genuine absence (ENOENT/ENOTDIR). A
    # present-but-unresolvable ``~/.memtomem`` or db link routes to the slow
    # path, where the inventory/stage machinery either removes it or names
    # the real failure — never a traceback, never a false "no state".
    if (
        registry_state.state == "NONE"
        and not _entry_present(state_dir)
        and not _entry_present(db_path)
        and not _registry_has_sentinels()
    ):
        # #2230: presence markers are not "state" for this decision — a live
        # one belongs to a running server and an abandoned one is inert — so
        # they do not keep this fast path from firing. They are still swept
        # on the way out: a handshake-only server killed with SIGKILL leaves
        # a marker behind, and a host with no store at all is exactly where
        # nothing else would ever come along to collect it.
        _sweep_stale_presence()
        click.echo("No memtomem state to remove (~/.memtomem/ does not exist).")
        label, lines = _binary_uninstall_hint(profile)
        _print_binary_hint(label, lines)
        return

    if config_error is not None:
        fallback = db_path == (_DEFAULT_STATE_DIR / _DEFAULT_DB_NAME).expanduser()
        used = "config unreadable, using defaults" if fallback else "part of the config is unusable"
        click.secho(f"  Warning: {used}: {config_error}", fg="yellow")
    reported_probe_warnings: list[str] = []
    record_narrowed_inventory_warning(
        reported_probe_warnings,
        server.probe_warning,
        emit=True,
        indent="  ",
    )

    inv = _collect_inventory(db_path)
    externals = _probe_external_integrations()

    _print_inventory(inv, keep_config=keep_config, keep_data=keep_data)
    _print_externals(externals)
    label, lines = _binary_uninstall_hint(profile)
    _print_binary_hint(label, lines)

    is_windows = sys.platform == "win32"

    # #1935: registry evidence is not operator-overridable — this block
    # runs before any ``--force`` handling on every platform. A held
    # sentinel is positive evidence of a live server even when it owns
    # neither ``server.pid`` (a secondary) nor a SQLite write lock (an
    # idle server); UNKNOWN (probe timeout / unreadable entry) and
    # UNTRUSTED (redirected/invalid probe path, #1942) are both
    # fail-closed — a timeout never means "empty" — but they prescribe
    # different remediations: only UNKNOWN can be fixed by retrying. No
    # ``--force`` hint is printed here: advertising an override that
    # does not apply would be false remediation.
    if registry_state.state != "NONE":
        click.echo("")
        if registry_state.state == "LIVE":
            click.secho(
                "A live memtomem instance (a memtomem-server or the Web UI) is "
                "registered for this user. Refusing to delete state — an active "
                "process holds the store open and deleting it risks corruption.",
                fg="red",
            )
            click.secho(
                "  Stop every memtomem-server (close editor sessions using "
                "memtomem) and any `mm web`, then retry. --force does not "
                "override this check.",
                fg="red",
            )
            _echo_daemon_hint()
        elif registry_state.state == "UNTRUSTED":
            _refuse_untrusted_registry(
                registry_state.untrusted_path,
                registry_state.untrusted_kind,
                registry_state.detail,
            )
        else:
            _refuse_unknown_registry()
        sys.exit(2)

    # #1949: an unprobeable pid file fails *closed* (alive=True) with
    # ``probe_error`` set. It must refuse here — before the observed-writer
    # messages below, which would falsely claim "flock is held by an active
    # writer" — and name the unreadable path instead. ``--force`` keeps its
    # existing heuristic authority: POSIX overrides (falls through to the
    # ``not force`` gate below), Windows never does (#730), which is exactly
    # ``(not force or is_windows)``.
    if server.alive and server.probe_error is not None and (not force or is_windows):
        click.echo("")
        _refuse_unverifiable_liveness(server, is_windows=is_windows)
        sys.exit(2)

    # Windows can't unlink files held by an open handle (WinError 32), so
    # `--force` cannot override a live writer — pretending it does would
    # leave the state dir half-wiped after `_delete_inventory` crashes
    # mid-run. Refuse cleanly with platform-specific guidance instead.
    # Tracked in #730.
    if force and is_windows and (server.alive or db_lock.locked):
        click.echo("")
        click.secho(
            "--force cannot wipe an open SQLite database on Windows; stop the writer first.",
            fg="red",
        )
        if server.alive and server.pid is not None:
            click.secho(
                f"  Stop the server (pid {server.pid}) and retry. Windows refuses to "
                "unlink files held by an open handle (WinError 32).",
                fg="red",
            )
        else:
            click.secho(
                "  Find the writer (Task Manager, `Get-Process`, or Sysinternals "
                "`handle.exe`), stop it, and retry. Windows refuses to unlink files "
                "held by an open handle (WinError 32).",
                fg="red",
            )
        sys.exit(2)

    if (server.alive or db_lock.locked) and not force:
        click.echo("")
        if server.alive:
            if server.pid is None:
                # Empty pid file but flock IS held — a live writer exists,
                # but the recorded pid was lost (typically a partial write
                # during startup, or a pre-fix concurrent server start that
                # truncated the file before bailing on the lock probe; see
                # server/__init__.py for the open(..., "a+") rationale).
                # ``_probe_pid_file`` only returns alive=True with the
                # ``pid_file`` field populated, so it is safe to dereference
                # here without a fallback.
                if is_windows:
                    click.secho(
                        "Server still running (pid unknown — an active writer holds "
                        "the lock, but the recorded pid is missing). Refusing to "
                        "delete state. Find the holder via Sysinternals `handle.exe` "
                        "or Resource Monitor.",
                        fg="red",
                    )
                else:
                    click.secho(
                        "Server still running (pid unknown — flock is held by an active "
                        "writer, but the recorded pid is missing). Refusing to delete "
                        f"state. Find the holder with `lsof {server.pid_file}`.",
                        fg="red",
                    )
            else:
                daemon = _live_daemon_for_pid(server.pid)
                label = "Server" if daemon is None else f"Shared daemon '{daemon}'"
                click.secho(
                    f"{label} still running (pid {server.pid}). Refusing to delete state — "
                    "an active server holds the SQLite WAL and deleting it risks corruption.",
                    fg="red",
                )
                if daemon is not None:
                    click.secho(f"  Stop it with `mm daemon stop {daemon}`.", fg="red")
            if is_windows:
                # On Windows --force cannot override (see #730 / branch above),
                # so don't suggest it.
                click.secho("  Stop the server first.", fg="red")
            else:
                click.secho("  Stop the server first, or pass --force to override.", fg="red")
        else:
            # db_lock.locked only — writer without .server.pid (mm web,
            # mm watchdog, ad-hoc script, ...). Point the user at the
            # platform-appropriate process inspection tool so they can
            # find it without another round-trip.
            click.secho(
                f"Another process holds a write lock on {db_path}. Refusing to delete "
                "state — an active writer can corrupt the WAL.",
                fg="red",
            )
            if is_windows:
                click.secho(
                    "  Find the writer (Task Manager, `Get-Process`, or Sysinternals "
                    "`handle.exe`) and stop it, then retry.",
                    fg="red",
                )
            else:
                click.secho(
                    f"  Find it with `lsof {db_path}` (or `ps aux | grep memtomem`), "
                    "stop it, or pass --force to override.",
                    fg="red",
                )
        sys.exit(2)

    # "Anything to delete?" is decided on the stage plan, not the printed
    # byte total: the inventory lists *files*, so a dangling owned-subdir
    # link (#1946), a live link to an empty directory, or an empty owned
    # directory is deletable state that contributes zero listed bytes and
    # zero listed files while ``_build_stage_plan`` still stages its
    # entry. ``_entry_present`` keeps the probe no-follow. This plan is
    # intentionally thrown away: ``_stage_inventory`` re-derives its own
    # after the confirmation prompt (which can sit for minutes), so the
    # destructive boundary probes fresh state — don't fold the two builds
    # into one shared value.
    gate_plan = _build_stage_plan(inv, keep_config=keep_config, keep_data=keep_data)
    if not any(_entry_present(p) for _, paths in gate_plan for p in paths):
        click.echo("\nNothing to delete with the current flags.")
        return

    # Confirmation. Non-TTY without -y → Abort (mirrors
    # feedback_click_prompt_needs_isatty_gate.md).
    if not yes:
        if not _isatty():
            click.secho(
                "Refusing to delete without confirmation in a non-interactive shell. "
                "Pass -y to proceed.",
                fg="red",
            )
            raise click.Abort()
        if not click.confirm("\nProceed with state deletion?", default=False):
            click.echo("Cancelled — no files were touched.")
            sys.exit(1)

    # #1935: liveness was sampled before the inventory print and — in the
    # interactive flow — a confirmation prompt the user can sit on for
    # minutes. Re-run every probe at the destructive boundary so a server
    # that started (or registered) meanwhile is refused instead of having
    # its live state staged. ``--force`` keeps exactly the authority it
    # had above: the POSIX stale-pid/db-lock heuristics, never registry
    # evidence and never Windows open-handle reality.
    #
    # #1936: the re-probe alone is still a snapshot — a server could open
    # the store between it and the first ``os.replace`` below. Take the
    # lifecycle barrier *exclusive* first and hold it across both, so a
    # starting server either blocks (it takes the barrier shared before
    # opening storage) or is already visible to the probes. Acquired only
    # here, never around the earlier probe: that one runs before a
    # confirmation prompt a user can sit on for minutes, and holding the
    # barrier there would fail-close legitimate server startups.
    try:
        barrier = _acquire_lifecycle_barrier()
    except _BarrierTimeout as exc:
        click.echo("")
        click.secho(
            f"A memtomem process is starting or holding the lifecycle "
            f"barrier ({exc}). Refusing to delete state — stop it and "
            "re-run mm uninstall.",
            fg="red",
        )
        _echo_daemon_hint()
        # Deliberately no ``--force`` hint: a held flock is never stale
        # (the kernel releases it when its holder dies), so there is
        # nothing here for --force to legitimately override.
        sys.exit(2)
    except OSError as exc:
        # Not contention: ``_acquire_barrier`` calls ``ensure_runtime_dir``
        # and opens the barrier file *outside* its poll loop, so a refused
        # runtime dir or an unopenable barrier path escapes here unwrapped —
        # and a non-contention lock-*call* I/O failure inside the poll loop
        # is normalized to ``OSError`` and escapes here too (#1957). There
        # is no process to stop — "stop it and re-run" would send the user
        # hunting for one that does not exist (#1870, #1951). Mirrors
        # ``mm reset``'s split (``reset_cmd._acquire_barrier_or_refuse``).
        click.echo("")
        click.secho(
            f"The lifecycle barrier could not be used ({exc}). Refusing to delete state.",
            fg="red",
        )
        click.secho(
            "  Repair the reported path, then retry — this is an "
            "infrastructure failure, not a running process.",
            fg="red",
        )
        # Deliberately no ``--force`` hint here either: an unusable barrier
        # path is infrastructure, not a stale heuristic to override.
        sys.exit(2)

    # ``finally`` is load-bearing: every refusal below raises ``SystemExit``
    # through it, and an in-process ``CliRunner`` invocation would otherwise
    # leak the exclusive hold into the surrounding process.
    try:
        server = _check_server_liveness(db_path)
        db_lock = _check_db_lock(db_path)
        registry_state = _probe_registry_liveness()
        record_narrowed_inventory_warning(
            reported_probe_warnings,
            server.probe_warning,
            emit=True,
            indent="  ",
        )
        heuristics_block = (server.alive or db_lock.locked) and (not force or is_windows)
        if registry_state.state == "UNTRUSTED":
            # A link that appeared while the user sat on the prompt is the
            # same persistent cause as above — "stop it and re-run" would be
            # as unactionable here as "retry in a moment" (#1942).
            click.echo("")
            _refuse_untrusted_registry(
                registry_state.untrusted_path,
                registry_state.untrusted_kind,
                registry_state.detail,
            )
            sys.exit(2)
        if registry_state.state == "UNKNOWN":
            # Transient here too: "a process became active" would claim
            # evidence the probe does not have — keep the retry advice.
            click.echo("")
            _refuse_unknown_registry()
            sys.exit(2)
        if (
            server.alive
            and server.probe_error is not None
            and registry_state.state != "LIVE"
            and (not force or is_windows)
        ):
            # #1949: a pid path that turned unprobeable while the user sat
            # on the prompt is a persistent fault, not "a process became
            # active" — name the path, don't claim an observed writer. Guard
            # on ``!= "LIVE"`` so positive (non-overridable) registry
            # evidence still wins: otherwise this gate's POSIX ``--force``
            # hint would advertise an override the LIVE refusal below forbids.
            click.echo("")
            _refuse_unverifiable_liveness(server, is_windows=is_windows)
            sys.exit(2)
        if registry_state.state == "LIVE" or heuristics_block:
            click.echo("")
            click.secho(
                "A memtomem process became active while uninstall was waiting for "
                "confirmation. Refusing to delete state — stop it and re-run "
                "mm uninstall.",
                fg="red",
            )
            _echo_daemon_hint()
            sys.exit(2)

        summary = _delete_inventory(inv, keep_config=keep_config, keep_data=keep_data)
    except _UninstallCrossFsError as exc:
        click.echo("")
        click.secho(
            f"Refusing to proceed: {_format_path(exc.src)} is on a different "
            f"filesystem than {_format_path(exc.anchor)}.",
            fg="red",
        )
        click.secho(
            "  Transactional uninstall stages files via os.replace, which is "
            "atomic only within a single filesystem. Move the contents to one "
            "filesystem and retry, or remove the affected paths manually.",
            fg="red",
        )
        sys.exit(2)
    except _UninstallStagingError as exc:
        click.secho(
            f"\nDeletion failed at {_format_path(exc.failing_path)}: {exc.original}",
            fg="red",
        )
        if not exc.rollback_errors:
            click.secho(
                "  Rolled back — no files were deleted.",
                fg="yellow",
            )
        else:
            click.secho(
                "  Rollback also failed; state is split between original "
                "locations and staging dirs. Move the contents listed below "
                "back to their original locations to recover:",
                fg="red",
            )
            for staged_path, rb_exc in exc.rollback_errors:
                click.secho(
                    f"    - {_format_path(staged_path)}: {rb_exc}",
                    fg="red",
                )
            for root in exc.staging_roots:
                click.secho(f"  Staging dir: {_format_path(root)}", fg="red")
        sys.exit(2)
    finally:
        barrier.release()

    click.secho(f"\nRemoved: {summary}.", fg="green")
    click.echo("Run the binary uninstall command above to complete removal.")
