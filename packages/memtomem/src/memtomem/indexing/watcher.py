"""File watcher: auto-reindex markdown files on change using watchdog."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import os
import random
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, cast

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver
from watchdog.observers.polling import PollingEmitter, PollingObserver
from watchdog.utils.dirsnapshot import DirectorySnapshot

from memtomem._runtime_paths import _hint_quote
from memtomem._settlement import settle_shielded_result
from memtomem.chunking.code_languages import NEVER_INDEX_EXTENSIONS
from memtomem.config import IndexingConfig
from memtomem.errors import NamespaceResolutionError, ProjectDirUnavailable, RetryableError
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.source_holds import RELINKED_HOLD
from memtomem.storage.sqlite_helpers import (
    fold_path_form,
    is_under_any_root,
    norm_path,
    resolve_path,
    stored_key_moved,
)

if TYPE_CHECKING:
    from watchdog.observers.api import ObservedWatch

    from memtomem.indexing.engine import IndexEngine
    from memtomem.models import IndexingStats
    from memtomem.search.pipeline import SearchPipeline

logger = logging.getLogger(__name__)

_STOP_SENTINEL = Path("/dev/null/__stop__")

# Max pending file-change events buffered between the watchdog thread and the
# async processor. It fills when more events arrive than the processor takes
# between two of its turns: the loop thread is held off during a burst, or the
# processor is busy flushing the previous batch (#2530). A dropped event marks
# its root for a rescan once the burst settles, so a drop costs a walk rather
# than a stale index; the dropped path itself is replayed then too, so a dropped
# delete is held outside search (#2532, #2498). The shutdown sentinel can still be dropped.
# Raising this makes rescans rarer on a very large tree; it does not make them
# unnecessary.
_WATCHER_QUEUE_MAXSIZE = 1000

_WATCH_ROOT_RECHECK_INTERVAL_S = 5.0
_WATCH_ROOT_PROBE_TIMEOUT_S = 2.0
# Bound the daemon threads that can outlive a timeout on stalled mounts.
_WATCH_ROOT_PROBE_LIMIT = 8

type _WatchRootIdentity = tuple[int, int]

# How long ``stop`` waits for the processor to flush and finish any rescan
# before cancelling it.
_STOP_FLUSH_TIMEOUT_S = 5.0

# Startup-backfill retry budget for retryable failures (issue #2021). A root
# whose walk fails with a ``RetryableError`` (namespace preservation could not
# read the store, issue #2005/#2018) — or whose run reports files in
# ``stats.retryable_errors`` — is re-walked up to this many attempts total,
# with exponential backoff between them. Re-running a root is cheap: the
# content-hash dedup skips unchanged chunks, so a retry costs a walk, not a
# re-embed. Bounded because backfill runs while the process warms up — a store
# that is still down after the last attempt gets the same log-and-continue the
# per-dir handler always applied, and the file waits for the next filesystem
# event or restart.
_BACKFILL_MAX_ATTEMPTS = 3
_BACKFILL_RETRY_BASE_S = 5.0
_HELD_RECHECK_INTERVAL_S = 300.0
_HELD_RECHECK_BATCH = 100
_HELD_PROBE_TIMEOUT_S = 2.0
# How often a recheck waiting on stalled held probes looks at a probe thread
# left by an earlier event loop, whose future can no longer settle (#3263).
_HELD_STALL_POLL_S = 1.0
# The start-time relink check (#2904): how often a start polls for an earlier
# check's stalled thread to finish, and the waits before retrying a journal
# write that met a busy database.
_RELINK_WAIT_POLL_S = 1.0
_RELINK_JOURNAL_RETRY_DELAYS_S = (0.1, 0.5, 2.0)
# How long the watchdog thread waits for a delete event's probe (#3031). A
# probe that does not answer in time counts as a delete.
_REMOVED_PROBE_TIMEOUT_S = 0.5


def _path_still_presents_its_file(path: Path) -> bool:
    """Whether ``path`` is a regular file reached through no symlink at all (#3031).

    Run on a probe thread for a delete event. A save that renames a temporary
    file over its target is reported as a delete of a path that still exists:
    watchdog's FSEvents observer ends the burst with one, and the polling
    observer reports the inode change as a delete and a create. Only a path
    whose every component is the one the rows were keyed to counts: a leaf or
    parent that became a link may present another file, and the stored rows
    must then be hidden as before (#2878, #2904). ``strict`` makes a component
    that cannot be resolved raise instead of returning the spelling unchanged.
    """
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return False
    return os.path.realpath(path, strict=True) == os.path.normpath(path)


def _held_probe(path: Path) -> tuple[str, bool]:
    """``source_state`` of a held path, and whether the path itself is a symlink.

    One worker-thread call for both, so the held recheck's timeout covers them.
    """
    from memtomem.storage.orphan_detect import source_state

    try:
        is_link = path.is_symlink()
    except OSError:
        is_link = False
    return source_state(path), is_link


def _start_watcher_probe[T](
    probe: Callable[[], T], *, name: str
) -> tuple[asyncio.Future[T], threading.Thread]:
    """Run a filesystem probe on a daemon thread and deliver its result to the loop.

    A blocked mount can outlive a timeout. The caller keeps the thread so it
    can avoid starting another behind it, even across event-loop restarts.
    A default-executor thread would also stall shutdown (#2908, #3263).
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def settle(setter: Callable[..., None], value: object) -> None:
        if not future.done():
            setter(value)

    def deliver(setter: Callable[..., None], value: object) -> None:
        try:
            loop.call_soon_threadsafe(settle, setter, value)
        except RuntimeError:
            pass  # The loop that asked has closed.

    def run() -> None:
        try:
            result = probe()
        except Exception as exc:
            deliver(future.set_exception, exc)
            return
        deliver(future.set_result, result)

    thread = threading.Thread(
        target=contextvars.copy_context().run,
        args=(run,),
        name=name,
        daemon=True,
    )
    thread.start()
    return future, thread


def _start_held_probe(
    path: Path,
) -> tuple[asyncio.Future[tuple[str, bool]], threading.Thread]:
    return _start_watcher_probe(lambda: _held_probe(path), name="memtomem-held-probe")


def _watch_root_identity(path: Path) -> _WatchRootIdentity | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISDIR(info.st_mode) else None


def _watch_root_identities(
    paths: Iterable[Path],
) -> dict[str, _WatchRootIdentity | None]:
    """Identify each configured directory, including currently absent roots.

    Keyed by the path's string, not the ``Path``: ``WindowsPath`` equality and
    hashing ignore case even on a directory with per-directory case sensitivity,
    so ``Vault`` and ``vault`` would be one key and one watch (#4042).
    """
    return {str(path): _watch_root_identity(path) for path in paths}


def _live_watches(observer: BaseObserver) -> set[ObservedWatch]:
    return {emitter.watch for emitter in observer.emitters if emitter.is_alive()}


def effective_watcher_backend(config: IndexingConfig) -> str:
    """Return the concrete watchdog backend selected for this runtime."""
    if config.watcher_backend == "auto":
        return "polling" if sys.platform == "darwin" else "native"
    return config.watcher_backend


def _stop_observer(observer: BaseObserver) -> None:
    """Stop *observer* and join its dispatcher thread if it ever started.

    An observer whose ``start`` failed part-way has stopped emitters but no
    dispatcher thread, and joining that raises ``RuntimeError: cannot join
    thread before it is started``.
    """
    observer.stop()
    if observer.is_alive():
        observer.join()


def _is_lock_sidecar_name(name: str) -> bool:
    """Return whether *name* has the ``.{name}.lock`` sidecar shape."""
    return name.startswith(".") and name.endswith(".lock")


def _entry_suffix_lower(name: str) -> str:
    """Return the suffix the event handler tests for a file called *name*.

    The handler matches ``Path(path).suffix``, whose rules change between Python
    versions (3.14 gives ``..md`` no suffix and ``a.`` the suffix ``.``), so this
    defers to ``Path`` rather than re-deriving them.
    """
    return Path(name).suffix.lower()


class _SnapshotEntry:
    """The part of ``os.DirEntry`` that ``DirectorySnapshot.walk`` reads."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


def _snapshot_from_entries(
    root: str, recursive: bool, entries: dict[str, os.stat_result]
) -> DirectorySnapshot:
    """Build a ``DirectorySnapshot`` of *entries* without reading the disk."""
    children: dict[str, list[_SnapshotEntry]] = {}
    for path in entries:
        if path != root:
            parent = os.path.normpath(os.path.dirname(path))
            children.setdefault(parent, []).append(_SnapshotEntry(os.path.basename(path)))

    def recorded_stat(path: str) -> os.stat_result:
        try:
            return entries[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    def recorded_listdir(path: str | None) -> Iterator[os.DirEntry[str]]:
        found = children.get(os.path.normpath(path or "."), [])
        return iter(cast("list[os.DirEntry[str]]", found))

    return DirectorySnapshot(
        root, recursive=recursive, stat=recorded_stat, listdir=recorded_listdir
    )


class _FilteredPollingObserver(PollingObserver):
    """PollingObserver whose snapshots skip lock sidecars and unsupported files (#3833)."""

    def __init__(self, config: IndexingConfig) -> None:
        self._supported: frozenset[str] = (
            frozenset(ext.lower() for ext in config.supported_extensions) - NEVER_INDEX_EXTENSIONS
        )
        # BaseObserver passes no keyword arguments to its emitter class before
        # watchdog 7, so bind them here, as watchdog's own PollingObserverVFS does.
        emitter_class = functools.partial(PollingEmitter, stat=os.stat, listdir=self._listdir)
        BaseObserver.__init__(
            self,
            cast("type[PollingEmitter]", emitter_class),
            timeout=config.watcher_poll_interval_ms / 1000.0,
        )

    def set_supported_extensions(self, extensions: frozenset[str]) -> None:
        """Change the filter without reporting files it newly admits or retires.

        A file whose extension becomes supported was present, unwatched, before
        the change; a native observer reports it only once it is next touched.
        Each emitter's last snapshot is therefore re-based to include such files
        as they stand now (and to drop retired ones), so the next poll does not
        report every one of them as created. Changes to files the old filter
        already covered stay pending for that poll.
        """
        with self._lock, contextlib.ExitStack() as held:
            emitters = [e for e in self.emitters if isinstance(e, PollingEmitter)]
            # Hold each emitter's poll lock so no poll sees the new filter
            # against a snapshot taken with the old one.
            for emitter in emitters:
                held.enter_context(emitter._lock)
            previous = self._supported
            self._supported = extensions
            admitted = extensions - previous
            retired = previous - extensions
            if not admitted and not retired:
                return
            for emitter in emitters:
                self._rebase_snapshot(emitter, admitted, retired)

    def _rebase_snapshot(
        self, emitter: PollingEmitter, admitted: frozenset[str], retired: frozenset[str]
    ) -> None:
        root = emitter.watch.path
        recursive = emitter.watch.is_recursive
        previous = emitter._snapshot
        if root not in previous.paths:
            # Not started yet: its first snapshot will use the new filter.
            return
        try:
            current = DirectorySnapshot(root, recursive=recursive, listdir=self._listdir)
        except OSError:
            # The next poll reports the failure (watchdog treats it as deletion).
            return

        entries: dict[str, os.stat_result] = {}
        for raw_path in previous.paths:
            st = previous.stat_info(raw_path)
            path = os.fsdecode(raw_path)  # str already: the watch path is str
            if (
                stat.S_ISDIR(st.st_mode)
                or _entry_suffix_lower(os.path.basename(path)) not in retired
            ):
                entries[path] = st
        known_dirs = {os.path.normpath(p) for p, st in entries.items() if stat.S_ISDIR(st.st_mode)}
        known_inodes = {(st.st_ino, st.st_dev) for st in entries.values()}
        for raw_path in current.paths - previous.paths:
            st = current.stat_info(raw_path)
            path = os.fsdecode(raw_path)
            if (
                not stat.S_ISDIR(st.st_mode)
                and _entry_suffix_lower(os.path.basename(path)) in admitted
                # A file in a directory the last poll did not see, or one whose
                # inode it saw under another name, is a pending create or move.
                and os.path.normpath(os.path.dirname(path)) in known_dirs
                and (st.st_ino, st.st_dev) not in known_inodes
            ):
                entries[path] = st
        emitter._snapshot = _snapshot_from_entries(root, recursive, entries)

    def _listdir(self, root: str | None) -> Iterator[os.DirEntry[str]]:
        supported = self._supported
        entries: list[os.DirEntry[str]] = []
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir():
                        entries.append(entry)
                        continue
                except OSError:
                    # Match DirectorySnapshot.walk, which suppresses stat errors
                    # such as a looping symlink.
                    continue
                name = entry.name
                if _is_lock_sidecar_name(name):
                    continue
                if _entry_suffix_lower(name) in supported:
                    entries.append(entry)
        return iter(entries)


def _create_observer(config: IndexingConfig) -> BaseObserver:
    if effective_watcher_backend(config) == "polling":
        return _FilteredPollingObserver(config)
    return Observer()


class _MarkdownEventHandler(FileSystemEventHandler):
    """Watchdog event handler that enqueues changed .md files."""

    def __init__(
        self,
        queue: asyncio.Queue[Path],
        loop: asyncio.AbstractEventLoop,
        supported_extensions: frozenset[str],
        on_overflow: Callable[[Path], None] | None = None,
        on_removed: Callable[[Path], None] | None = None,
    ) -> None:
        super().__init__()
        self._queue = queue
        self._loop = loop
        self._supported = (
            frozenset(ext.lower() for ext in supported_extensions) - NEVER_INDEX_EXTENSIONS
        )
        self._on_overflow = on_overflow
        self._on_removed = on_removed

    def _enqueue(self, path: str, *, removed: bool = False) -> None:
        p = Path(path)
        if p.suffix.lower() in self._supported:
            if removed and self._on_removed is not None:
                self._on_removed(p)
            # ``call_soon_threadsafe`` only *schedules* the put — a full queue
            # raises ``QueueFull`` later, inside the event loop's callback
            # runner, so the try/except must live in the callback itself
            # (catching it here is dead code and drops surface as unhandled
            # "Exception in callback" tracebacks instead of the warning).
            self._loop.call_soon_threadsafe(self._put_or_warn, p)

    def _put_or_warn(self, p: Path) -> None:
        """Runs on the event loop thread; drop loudly when the queue is full.

        With an ``on_overflow`` callback the drop is handed to it, which both
        logs and schedules recovery; without one the drop is only logged.
        """
        try:
            self._queue.put_nowait(p)
        except asyncio.QueueFull:
            if self._on_overflow is not None:
                self._on_overflow(p)
            else:
                logger.warning("File watcher queue full, dropping event for %s", p)

    def on_modified(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(str(event.src_path))

    def on_attrib(self, event: FileSystemEvent) -> None:
        # watchdog 7.0 reports some metadata-only changes as their own event:
        # every inotify IN_ATTRIB (6.0 reported it as a modification) and, when
        # polling, a mode, ownership or flags change. 6.0 never calls this. A
        # file made unreadable must still reach the indexer, whose failed read
        # holds the source out of search (#3082).
        if not event.is_directory:
            self._enqueue(str(event.src_path))

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._enqueue(str(event.src_path))

    def on_deleted(self, event: FileSystemEvent) -> None:
        # Persist the source check before debounce can lose the path. Its
        # chunks become hidden immediately and remain stored until recovery or
        # explicit cleanup (#1566, #2498). ``on_removed`` skips the check for a
        # path still a regular file, which a rename-over save reports as
        # deleted (#3031); the event is queued either way.
        if not event.is_directory:
            self._enqueue(str(event.src_path), removed=True)

    def on_moved(self, event: FileSystemEvent) -> None:
        # #1566: enqueue BOTH paths. The old path is held outside search and
        # the new path is indexed. The suffix filter in
        # ``_enqueue`` still admits a .md ``src`` even when the file was renamed
        # away to a non-.md ``dest`` (rename-away), so the stale chunks are
        # hidden in that case too. Previously only ``dest`` was enqueued,
        # orphaning the old path's chunks on every rename/move.
        if not event.is_directory:
            self._enqueue(str(event.src_path), removed=True)
            self._enqueue(str(event.dest_path))


class FileWatcher:
    """Watches configured directories and triggers re-indexing on file changes.

    Runs as an asyncio task alongside the MCP server and the web server
    (``memtomem.web.app``). ``start()`` does two things:

    1. Registers a ``recursive=True`` ``watchdog`` ``Observer`` on each
       existing ``memory_dir`` so future create/modify/move events trigger
       a debounced re-index. Always on — this is the ambient behavior
       that lets the running server pick up edits.
    2. **Opt-in startup backfill** (gated by
       ``IndexingConfig.startup_backfill``, default False): when enabled,
       walks each watched dir via ``IndexEngine.index_path(recursive=True)``
       to catch files the observer didn't see (server was down when they
       landed, or the dir was newly added to ``memory_dirs``). Idempotent
       via content-hash dedup; runs as a background task so a slow walk
       doesn't block startup. Default False because an unconditional
       startup walk reintroduces the PR #295 failure mode — a silent
       multi-minute CPU embed job blocking the server on first install.
       Users opt in via the ``mm init`` wizard's seed prompt or by
       editing ``indexing.startup_backfill`` directly.
    """

    def __init__(
        self,
        index_engine: IndexEngine,
        config: IndexingConfig,
        debounce_ms: int | None = None,
        *,
        search_pipeline: SearchPipeline | None = None,
    ) -> None:
        self._engine = index_engine
        self._config = config
        # Optional so the many test constructors keep working; both production
        # call sites (server/context.py, web/app.py) pass the live pipeline so
        # a watched-file edit drops the search result cache (#2141).
        self._search_pipeline = search_pipeline
        self._debounce_s = (
            config.watcher_debounce_ms if debounce_ms is None else debounce_ms
        ) / 1000.0
        self._max_wait_s = config.watcher_max_wait_ms / 1000.0
        self._retry_attempts: dict[Path, int] = {}
        self._retry_after: dict[Path, float] = {}
        # Passes per path that returned ``stats.retryable_errors`` (#4218),
        # bounded by ``_BACKFILL_MAX_ATTEMPTS``: such a pass may have called an
        # embedding provider, so an outage is not retried forever.
        self._stats_retry_attempts: dict[Path, int] = {}
        # What the processor has taken off the queue and not settled. Replaced
        # per run and only changed in place, so ``stop`` can read it (#4047).
        self._pending: set[Path] = set()
        # Token of the ``deferred_reindexes`` row this watcher last wrote or
        # read per path. A row is deleted only by its token.
        self._deferred_tokens: dict[Path, str] = {}
        self._observer: BaseObserver | None = None
        # Track what the live observer actually is instead of deriving it from
        # ``_config``: callers may replace or mutate the config before asking
        # us to reconfigure, while the observer itself keeps its old backend.
        self._observer_backend: str | None = None
        # Why the last ``start`` ran without an observer, as "Type: message";
        # ``None`` when it started one or never ran. Diagnostic only — whether
        # live events flow is ``live_events``.
        self._observer_error: str | None = None
        # An observer whose start failed and whose cleanup failed too. Held
        # apart from ``_observer`` so ``reconfigure`` never swaps over it, and
        # kept until a ``stop`` manages to stop it: until then ``start``
        # refuses, because a new observer would run beside emitters nothing
        # could stop any more.
        self._failed_observer: BaseObserver | None = None
        self._queue: asyncio.Queue[Path] = asyncio.Queue(maxsize=_WATCHER_QUEUE_MAXSIZE)
        self._task: asyncio.Task[None] | None = None
        self._backfill_task: asyncio.Task[None] | None = None
        self._pending_replay_task: asyncio.Task[None] | None = None
        self._deferred_replay_task: asyncio.Task[None] | None = None
        self._held_recheck_task: asyncio.Task[None] | None = None
        self._watch_root_task: asyncio.Task[None] | None = None
        # A timed-out probe can outlive stop/start, like a held-source probe.
        self._watch_root_probes: dict[str, threading.Thread] = {}
        self._relink_scan_task: asyncio.Task[None] | None = None
        # The start-time relink check's thread. Kept across stop/start: one
        # stalled on a mount outlives the task, and even the event loop, that
        # started it, and a new start must not add another behind it.
        self._relink_scan_thread: threading.Thread | None = None
        # Held-source probes not yet settled, each with its thread (#3263). Kept
        # across stop/start, like the relink thread: one stalled on a mount
        # still counts against the next lifecycle's budget. An entry leaves when
        # its future settles, or at the next ``_prune_stalled_probes`` once its
        # thread has ended: a probe that finishes after its loop has closed
        # never settles its future.
        self._stalled_probes: dict[asyncio.Future[tuple[str, bool]], threading.Thread] = {}
        self._held_cursor = 0
        # Replaced when ``start`` runs on a loop other than the last one
        # (``_wakeup_for_loop``): an asyncio primitive binds to the first loop
        # that waits on it (#3552). ``_recheck_wake_target`` pairs the current
        # event with its loop in one attribute, so a relink thread reading it
        # never sees one loop's event with another's loop.
        self._recheck_wakeup = asyncio.Event()
        self._recheck_wake_target: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None
        self._journal_failures = 0
        # Delete-event probe threads that outlived their wait (#3031). Shared by
        # every observer this watcher runs (``reconfigure`` briefly has two on
        # one handler), so the lock guards the set, never a wait. Threads, not
        # futures: whether one is still running does not depend on a loop.
        self._removed_probe_lock = threading.Lock()
        self._stalled_removed_probes: set[threading.Thread] = set()
        self._handler: _MarkdownEventHandler | None = None
        # Keyed by ``str(root)``: a ``Path`` key folds case on Windows (#4042).
        self._watches: dict[str, ObservedWatch] = {}
        self._watch_root_ids: dict[str, _WatchRootIdentity | None] = {}
        # Queue-overflow recovery (#2530). ``_rescan_due`` maps a root to the
        # number of events dropped under it since its last rescan began;
        # ``_rescanning`` is the root whose walk is in flight, kept apart so a
        # walk cancelled by ``stop`` is still reported as unfinished;
        # ``_rescan_attempts`` counts retryable failures per root, not drops.
        # ``_dropped_paths`` holds the dropped paths themselves per root, taken
        # together with ``_rescan_due`` and replayed as events (#2532).
        self._rescan_due: dict[Path, int] = {}
        self._dropped_paths: dict[Path, set[Path]] = {}
        self._rescanning: Path | None = None
        self._rescan_attempts: dict[Path, int] = {}
        # Serializes every change to the observer/handler/task triple:
        # ``start``, ``stop`` and ``reconfigure``. It used to guard only
        # ``reconfigure``, which was enough while the only start and stop
        # happened at lifespan entry and exit. A watcher that a degraded start
        # leaves stopped can now be started later by an embedding reset
        # (#2188), so a memory-dir route or the hot-reloader can be
        # reconfiguring this instance while that start — or the stop that
        # cleans up after a failed one — is midway through replacing the very
        # handles ``reconfigure`` reads.
        #
        # Taken only through ``_lifecycle_lock_for_loop``. One loop at a time: to
        # reuse this watcher on another loop, await a successful ``stop`` on the
        # old one and close it. The lock is then replaced for the new loop; a
        # call from another loop while the old one is still open is refused.
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_lock_loop: asyncio.AbstractEventLoop | None = None

    def _lifecycle_lock_for_loop(self) -> asyncio.Lock:
        """The lifecycle lock for the running loop, replaced when the loop changed (#3552).

        A lock contended on one loop raises on its next contended acquire on
        another. It is replaced only once the loop it was made for is closed:
        a closed loop runs no task again, so nothing there can resume to hold
        the old lock or be queued on it. ``locked()`` would not prove that,
        since it reads false between a release and the queued waiter resuming.
        Nothing here awaits, so the check and the replacement happen together
        on the calling loop.
        """
        loop = asyncio.get_running_loop()
        previous = self._lifecycle_lock_loop
        if previous is not loop:
            if previous is not None and not previous.is_closed():
                raise RuntimeError(
                    "this file watcher is in use on another event loop; stop it there "
                    "and close the event loop it last ran on before using it on this one"
                )
            self._lifecycle_lock = asyncio.Lock()
            self._lifecycle_lock_loop = loop
        return self._lifecycle_lock

    def _wakeup_for_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Give ``loop`` a wakeup event of its own, once per loop (#3552).

        A start on the loop the event already belongs to keeps it, so a wake
        in flight across a same-loop restart lands where the new recheck
        waits. On another loop a new event is made, and it starts set. A wake
        still queued on the old loop is lost with it (the lifecycle lock
        requires that loop to be closed by now), and so is one a relink thread
        sends there after it closed. Either was for a key journaled before
        this start replaced the target, so a pass of the new recheck that
        reads the store finds it, and the set event skips one interval wait
        when the first pass fails (#3851). The cost is at most one extra pass
        per start on a new loop.

        The first start has no earlier loop and keeps the old event's state:
        a wake made before it (``reconfigure`` with no observer) still cuts
        short the retry wait. ``is_set`` binds no loop, so reading the old
        event is safe.
        """
        target = self._recheck_wake_target
        if target is not None and target[0] is loop:
            return
        wakeup = asyncio.Event()
        if target is not None or self._recheck_wakeup.is_set():
            wakeup.set()
        self._recheck_wakeup = wakeup
        self._recheck_wake_target = (loop, wakeup)

    def _invalidate_if_mutated(self, stats: IndexingStats) -> None:
        """Drop the search result cache when a run actually wrote something.

        The cache is keyed on query + filters, never on content (#2141), so
        without this a query warmed just before a watched-file edit keeps
        answering from the pre-edit cache for up to ``search.cache_ttl``.
        Gated on ``mutated`` rather than the counters because a tag-only or
        validity-only edit is deliberately reported as ``skipped``.
        """
        if self._search_pipeline is not None and stats.mutated:
            self._search_pipeline.invalidate_cache()

    def _active_extensions(self, config: IndexingConfig | None = None) -> frozenset[str]:
        from memtomem.indexing.engine import IndexEngine

        cfg = config if config is not None else self._config
        if isinstance(self._engine, IndexEngine) and cfg is self._engine._config:
            return self._engine.active_extensions()
        return frozenset(ext.lower() for ext in cfg.supported_extensions) - NEVER_INDEX_EXTENSIONS

    def _make_handler(self, loop: asyncio.AbstractEventLoop) -> _MarkdownEventHandler:
        """Build the event handler that feeds this watcher's queue."""
        return _MarkdownEventHandler(
            self._queue,
            loop,
            self._active_extensions(),
            on_overflow=self._note_overflow,
            on_removed=self._journal_removed,
        )

    def _journal_removed(self, path: Path) -> None:
        storage = getattr(self._engine, "_storage", None)
        if storage is None:
            return
        journal = (
            getattr(storage, "queue_source_check_sync", None)
            if hasattr(type(storage), "queue_source_check_sync")
            else None
        )
        if journal is None:
            return
        if self._removed_path_present(path):
            logger.debug("Delete event for a path that is still a regular file: %s", path)
            return
        try:
            journal(path)
            self._journal_failures = 0
        except Exception:
            if self._journal_failures == 0:
                logger.warning(
                    "Could not journal deleted watcher path %s; live queue recovery remains active",
                    path,
                    exc_info=True,
                )
            else:
                logger.debug("Could not journal deleted watcher path %s", path, exc_info=True)
            self._journal_failures += 1

    def _removed_path_present(self, path: Path) -> bool:
        """Whether a deleted event's path is still its regular file (#3031).

        Runs on the watchdog thread, before the journal. The check itself runs
        on a daemon thread and is waited for at most ``_REMOVED_PROBE_TIMEOUT_S``:
        a detached mount can block a filesystem call indefinitely. A probe that
        outlives its wait is kept, and while one is still running no other
        starts, so a dead mount costs one wait and no thread per later event.
        Every outcome but a timely "present" answers ``False`` and the delete is
        journaled as before: a stalled earlier probe, a thread that cannot
        start, a timeout, an error, or a path that is not a regular file reached
        through no link. On a slow but responsive filesystem each delete event
        can hold the observer up by up to the wait; watchdog's FSEvents and
        polling emitters already stat the paths they report on their own
        threads before the event gets here.
        """
        with self._removed_probe_lock:
            self._stalled_removed_probes = {t for t in self._stalled_removed_probes if t.is_alive()}
            if self._stalled_removed_probes:
                return False

        outcome: list[bool] = []

        def run() -> None:
            try:
                outcome.append(_path_still_presents_its_file(path))
            except Exception:
                outcome.append(False)

        thread = threading.Thread(target=run, name="memtomem-removed-probe", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            return False
        thread.join(_REMOVED_PROBE_TIMEOUT_S)
        if thread.is_alive():
            with self._removed_probe_lock:
                self._stalled_removed_probes.add(thread)
            logger.warning("Delete-event probe timed out; hiding %s until it is reindexed", path)
            return False
        return outcome == [True]

    def _configured_roots(self) -> list[Path]:
        return [resolve_path(Path(d).expanduser()) for d in self._config.all_index_roots()]

    def _note_overflow(self, path: Path) -> None:
        """Record a dropped event so its root is rescanned (#2530).

        Runs on the loop thread, from ``_put_or_warn``. A drop cannot tell
        whether the file had changed, so the whole root is walked once the
        burst settles; content-hash dedup keeps unchanged files cheap. The
        root is the most specific configured one, matching the engine's
        containment rule, so a nested root is walked instead of its parent.
        The path is kept as well: a walk only visits files that exist, so a
        dropped delete is replayed as its own event (#2532).
        Only the first drop per root per episode is a warning; the rest are
        debug lines, since the rescan covers them all.
        """
        roots = [r for r in self._configured_roots() if path.is_relative_to(r)]
        if not roots:
            # The root was removed after the event fired; nothing to recover.
            logger.warning(
                "File watcher queue full, dropping event for %s (under no configured root)",
                path,
            )
            return
        root = max(roots, key=lambda r: len(r.parts))
        drops = self._rescan_due.get(root, 0)
        self._rescan_due[root] = drops + 1
        self._dropped_paths.setdefault(root, set()).add(path)
        if drops == 0:
            logger.warning(
                "File watcher queue full, dropping event for %s; will rescan %s "
                "once the burst settles",
                path,
                root,
            )
        else:
            logger.debug("File watcher queue full, dropping event for %s", path)

    @property
    def live_events(self) -> bool:
        """Whether file events reach this watcher: it runs and holds an observer."""
        return self._task is not None and self._observer is not None

    @property
    def observer_error(self) -> str | None:
        """Why the last ``start`` ran without an observer, or ``None``."""
        return self._observer_error

    async def start(self) -> None:
        """Schedule the watched roots and start the observer and processor task.

        An observer that cannot be built, scheduled or started does not fail
        the start (#3080): the watcher runs on without live events, recording
        why in ``observer_error``, and its source checks and backfill still
        run — they guard the index whether or not events arrive.

        A watcher may be started again on another event loop once it has been
        stopped on the old one and that loop is closed (#3552).
        """
        async with self._lifecycle_lock_for_loop():
            if self._failed_observer is not None:
                raise RuntimeError(
                    "the observer of an earlier failed start could not be stopped; "
                    "restart the server to resume file watching"
                )
            loop = asyncio.get_running_loop()
            # A fresh queue per lifecycle. ``stop`` signals the processor by
            # enqueueing a sentinel, and a processor that misses it — the five
            # second wait times out and the task is cancelled — leaves it
            # sitting in the queue. Reusing that queue would hand the next
            # processor a stale stop order: it would exit at once while the
            # caller recorded a started watcher, so an embedding reset would
            # report file watching back on with nothing draining events.
            # Pending events from the stopped lifecycle go with it; ``stop``
            # recorded them, and the deferred replay below queues them again.
            self._queue = asyncio.Queue(maxsize=_WATCHER_QUEUE_MAXSIZE)
            # Reset before the observer starts, never in ``_process_events``:
            # the observer can deliver, and overflow, before the processor
            # takes its first turn, and that drop must survive to be rescanned.
            self._rescan_due.clear()
            self._dropped_paths.clear()
            self._rescanning = None
            self._rescan_attempts.clear()
            self._pending = set()
            self._deferred_tokens.clear()
            self._wakeup_for_loop(loop)
            handler = self._make_handler(loop)
            self._handler = handler
            backend = effective_watcher_backend(self._config)
            logger.info("File watcher backend: %s", backend)

            # Remember absent roots as well, so they can be watched when
            # they appear. Startup backfill still walks only present roots.
            self._watch_root_ids = _watch_root_identities(self._configured_roots())
            watched = [
                Path(key) for key, identity in self._watch_root_ids.items() if identity is not None
            ]

            self._observer_error = None
            self._start_observer(handler, backend, watched)
            self._task = asyncio.create_task(self._process_events())
            if self._observer is not None:
                self._watch_root_task = asyncio.create_task(self._recheck_watch_roots())
            self._pending_replay_task = asyncio.create_task(self._replay_pending_checks())
            self._deferred_replay_task = asyncio.create_task(
                self._replay_deferred_edits(self._present_root_prefixes())
            )
            self._held_recheck_task = asyncio.create_task(self._recheck_held_loop())
            self._relink_scan_task = asyncio.create_task(self._journal_relinked_keys())
            if watched and self._config.startup_backfill:
                self._backfill_task = asyncio.create_task(self._backfill_existing(watched))

    def _start_observer(
        self, handler: _MarkdownEventHandler, backend: str, roots: list[Path]
    ) -> None:
        """Build, schedule and start an observer on *roots*; publish it on success.

        Only the observer's own operations are guarded. watchdog 7.0 re-raises
        a native stream that failed to start out of ``Observer.start`` (6.0
        logged it in the emitter thread), and an unguarded raise here failed
        the whole server start, every tool call with it (#3080). A
        ``BaseException`` still propagates, with the observer published so the
        caller's ``stop`` can clean up after it, as before.
        """
        observer: BaseObserver | None = None
        watches: dict[str, ObservedWatch] = {}
        try:
            observer = _create_observer(self._config)
            if isinstance(observer, _FilteredPollingObserver):
                observer.set_supported_extensions(handler._supported)
            for root in roots:
                watches[str(root)] = observer.schedule(handler, str(root), recursive=True)
                logger.info("Watching %s for changes", root)
            observer.start()
        except Exception as exc:
            self._observer_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "The %s file watcher could not start (%s): file edits are not picked "
                "up live until the server restarts; source checks keep running",
                backend,
                self._observer_error,
                exc_info=True,
            )
            if observer is not None:
                # Held *before* the cleanup and released only after it, so a
                # cleanup cut short by a ``BaseException`` still leaves the
                # handle where ``stop`` retries it and ``start`` refuses.
                self._failed_observer = observer
                try:
                    _stop_observer(observer)
                    self._failed_observer = None
                except Exception:
                    logger.warning(
                        "Could not stop the file watcher's observer after its start "
                        "failed; file watching cannot start again until the server restarts",
                        exc_info=True,
                    )
            return
        except BaseException:
            if observer is not None:
                self._observer = observer
                self._observer_backend = backend
                self._watches.update(watches)
            raise
        self._observer = observer
        self._observer_backend = backend
        self._watches.update(watches)

    async def _probe_watch_root(self, path: str) -> _WatchRootIdentity | None:
        probes = {
            root: thread for root, thread in self._watch_root_probes.items() if thread.is_alive()
        }
        self._watch_root_probes = probes
        if path in probes or len(probes) >= _WATCH_ROOT_PROBE_LIMIT:
            return None
        try:
            future, probes[path] = _start_watcher_probe(
                lambda: _watch_root_identity(Path(path)),
                name="memtomem-watch-root-probe",
            )
            return await asyncio.wait_for(future, _WATCH_ROOT_PROBE_TIMEOUT_S)
        except (TimeoutError, RuntimeError):
            logger.debug("Could not check file watch root %s", path, exc_info=True)
            return None

    async def _recheck_watch_roots(self) -> None:
        """Restore watches for reappeared directories and queue a catch-up scan."""
        while True:
            await asyncio.sleep(_WATCH_ROOT_RECHECK_INTERVAL_S)
            observer, handler = self._observer, self._handler
            if observer is None or handler is None or not observer.is_alive():
                continue
            root_ids = self._watch_root_ids
            for path in tuple(root_ids):
                identity = await self._probe_watch_root(path)
                async with self._lifecycle_lock_for_loop():
                    # Reconfigure can replace the root map or the observer
                    # while the probe is outside the lifecycle lock.
                    if (
                        root_ids is not self._watch_root_ids
                        or observer is not self._observer
                        or not observer.is_alive()
                    ):
                        break
                    if identity is None:
                        continue
                    watch = self._watches.get(path)
                    if watch in _live_watches(observer) and root_ids[path] == identity:
                        continue
                    try:
                        if watch is not None:
                            try:
                                observer.unschedule(watch)
                            finally:
                                # Watchdog can remove the emitter before its
                                # teardown raises. Drop a detached local watch
                                # so the next pass can try registering again.
                                if not any(e.watch == watch for e in observer.emitters):
                                    self._watches.pop(path, None)
                        self._watches[path] = observer.schedule(handler, path, recursive=True)
                    except Exception:
                        logger.debug("Could not restore file watch for %s", path, exc_info=True)
                        continue
                    root_ids[path] = identity
                    self._rescan_due.setdefault(Path(path), 0)
                    logger.info("Restored file watching for %s; queued a catch-up scan", path)

    async def _replay_pending_checks(self) -> None:
        storage = getattr(self._engine, "_storage", None)
        if storage is None:
            return
        getter = (
            getattr(storage, "get_pending_source_checks", None)
            if hasattr(type(storage), "get_pending_source_checks")
            else None
        )
        if getter is None:
            return
        try:
            for path in await getter():
                await self._queue.put(path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not replay pending watcher source checks")

    def _present_root_prefixes(self) -> tuple[str, ...]:
        """Text prefixes of the paths events carry under the roots present now.

        These are the roots ``start`` just found and watches, by the keys it
        watches them under. A root absent at an earlier start was watched by what
        its path resolved to then; if it has since appeared as a symlink, that is
        not its key now. So each root also counts with only its parent resolved,
        and as configured, unless that contains ``..``: after a link, dropping it
        as text names another directory. A root with several missing levels that
        come back as links can still have another spelling; its rows wait until a
        start finds one of these.
        """
        spellings: set[str] = set()
        for configured, watched in zip(
            self._config.all_index_roots(), self._configured_roots(), strict=True
        ):
            if self._watch_root_ids.get(str(watched)) is None:
                continue
            spelled = Path(configured).expanduser()
            # The parent as written, not ``abspath``'s: ``link/..`` is the parent
            # of the link's target.
            parent_resolved = resolve_path(spelled.parent) / spelled.name
            spellings |= {str(watched), str(parent_resolved)}
            if ".." not in spelled.parts:
                spellings.add(os.path.abspath(spelled))
        return tuple(fold_path_form(s).casefold().rstrip(os.sep) + os.sep for s in spellings)

    async def _replay_deferred_edits(self, roots: tuple[str, ...]) -> None:
        """Queue the edits an earlier watcher on this store could not index (#4047).

        Takes the paths a live event would deliver: an active extension, under
        one of *roots* (``_present_root_prefixes``). Other rows stay for a
        watcher that accepts them; the store may be shared with a server
        configured differently.

        The root is matched on the path's text alone: a row may name a path on a
        detached mount, and resolving that could block the loop. Case is ignored,
        which can only let a path through: ``_reindex`` makes the real check, and
        a path it turns away keeps its row.
        """
        storage = getattr(self._engine, "_storage", None)
        if not roots or storage is None or not hasattr(type(storage), "get_deferred_reindexes"):
            return
        extensions = self._active_extensions()
        try:
            for path, token in await storage.get_deferred_reindexes():
                if path.suffix.lower() not in extensions:
                    continue
                if not fold_path_form(str(path)).casefold().startswith(roots):
                    continue
                # An edit deferred since the rows were read has a newer token.
                self._deferred_tokens.setdefault(path, token)
                await self._queue.put(path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not replay the edits deferred before this start")

    async def _write_deferred(self, record: Iterable[Path], settled: dict[Path, str]) -> None:
        """Record edits for a retry after a restart, and drop the settled ones (#4047).

        ``settled`` maps a path to the token its row had when the pass that
        settled it began. A row recorded since, for a newer edit or by another
        watcher, has another token and stays. Best effort: on a failure the
        edits stay in memory as before, and their next deferral records them.
        """
        storage = getattr(self._engine, "_storage", None)
        if storage is None or not hasattr(type(storage), "defer_reindexes"):
            return
        record = list(record)
        if not record and not settled:
            return
        try:
            async with storage.transaction(wait=WRITER_WAIT_S):
                token = await storage.defer_reindexes(record)
                await storage.clear_deferred_reindexes(settled.items())
        except Exception as exc:
            if record:
                logger.warning(
                    "Could not record %d deferred edit(s): %s; they are lost if the "
                    "server stops before they are indexed",
                    len(record),
                    exc,
                )
            else:
                # The rows stay, which costs the next start one more pass each.
                logger.debug("Could not drop settled deferred edits", exc_info=True)
            return
        for path, old in settled.items():
            if self._deferred_tokens.get(path) == old:
                del self._deferred_tokens[path]
        self._deferred_tokens.update(dict.fromkeys(record, token))

    async def _record_unsettled(self) -> None:
        """Record every edit this watcher has accepted and not settled (#4047)."""
        queued: list[Path] = []
        while not self._queue.empty():
            queued.append(self._queue.get_nowait())
        for path in queued:
            self._queue.put_nowait(path)
        await self._write_deferred({*self._pending, *queued} - {_STOP_SENTINEL}, {})

    async def _journal_relinked_keys(self) -> None:
        """Journal each stored key whose file became a symlink while no watcher ran (#2904).

        A relink this watcher sees is held by ``_hold_relinked_leaf``. One made
        while no server or ``mm web`` was running produces no event, so every
        stored key is checked once per start, by the leaf rule of
        :func:`~memtomem.storage.orphan_detect.iter_relinked_leaf_keys`, and
        each one found is journaled as a pending source check, as a delete
        event would be. A pending source is hidden from search at once, and the
        held recheck, woken for it, settles what the path is now: a key that
        still resolves elsewhere is held ``source_relinked``, a file restored in
        the meantime is indexed and shown, a dangling link stays hidden. The
        journal survives a restart, so a key found is not lost.

        The ``lstat``s and journal writes run in one daemon thread, which
        retries a write that meets a busy database. A mount that stalls blocks
        only that thread: startup goes on and process exit does not wait for
        it. A later start that finds the thread still alive waits for it to
        finish rather than queue another behind it, then checks afresh. A key
        in a Unicode form from before keys were folded is skipped: indexing
        releases only under the folded key, so no index pass would lift a hold
        under the unfolded one (#2907). Opening the store moved every such key
        it could to the folded key (#2926).
        """
        from memtomem.storage.orphan_detect import iter_relinked_leaf_keys, orphan_candidate_sources

        storage = getattr(self._engine, "_storage", None)
        if storage is None or not hasattr(type(storage), "queue_source_check_sync"):
            return
        previous = self._relink_scan_thread
        if previous is not None and previous.is_alive():
            logger.warning("A previous relink check is still stalled; waiting for it to finish")
            while previous.is_alive():
                await asyncio.sleep(_RELINK_WAIT_POLL_S)
        try:
            candidates = await orphan_candidate_sources(storage)
        except Exception:
            logger.exception("Could not read stored sources for the relink check")
            return

        # Only for a check run without ``start`` (no wake target yet).
        started_on = asyncio.get_running_loop()

        def wake_recheck() -> None:
            # The event current now, after the key was journaled, on its own
            # loop (#3552). A check that outlives ``stop`` and a ``start`` on
            # another loop wakes the recheck now running there; since the key
            # was written first, a recheck whose first read came earlier is
            # woken, and one that reads later sees the key. A wake this read
            # sends to a loop that then closes is covered by the next start
            # (``_wakeup_for_loop``). Read once: the pair is one attribute.
            target = self._recheck_wake_target
            loop, wakeup = target if target is not None else (started_on, self._recheck_wakeup)
            try:
                loop.call_soon_threadsafe(wakeup.set)
            except RuntimeError:
                pass  # That lifecycle's loop has closed; nothing waits on it.

        def journal(key: Path) -> None:
            error: Exception | None = None
            for delay in (0.0, *_RELINK_JOURNAL_RETRY_DELAYS_S):
                time.sleep(delay)
                try:
                    if storage.queue_source_check_sync(key):
                        logger.info("Source became a symlink; rechecking it: %s", key.name)
                        wake_recheck()
                    return
                except Exception as exc:
                    error = exc
            logger.error(
                "Could not journal relinked source %s until the next start: %s", key, error
            )

        def scan() -> None:
            try:
                keys = sorted(
                    (key for key in candidates if fold_path_form(str(key)) == str(key)), key=str
                )
                for key in iter_relinked_leaf_keys(keys):
                    journal(key)
            except Exception as exc:
                logger.warning("Relink check failed: %s", exc)

        thread = threading.Thread(
            target=contextvars.copy_context().run,
            args=(scan,),
            name="memtomem-relink-check",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError as exc:
            logger.warning("Could not start the relink check: %s", exc)
            return
        self._relink_scan_thread = thread

    def _forget_probe(self, probe: asyncio.Future[tuple[str, bool]]) -> None:
        # A settled probe has delivered, so it is not stalled even if its
        # thread has yet to return.
        self._stalled_probes.pop(probe, None)
        # A probe that fails after its wait timed out has no awaiter left:
        # ``shield`` drops its own callback when the outer wait is cancelled
        # while the probe is pending. Retrieve the exception here, or asyncio
        # reports it as never retrieved when the future is collected.
        if not probe.cancelled():
            probe.exception()

    def _prune_stalled_probes(self) -> None:
        """Drop the stalled probes that settled or whose thread has ended (#3263).

        A settled one may still be here with its ``_forget_probe`` callback
        queued; that callback still runs and retrieves its exception.
        """
        for probe, thread in list(self._stalled_probes.items()):
            if probe.done() or not thread.is_alive():
                del self._stalled_probes[probe]

    async def _wait_for_a_stalled_probe(self) -> None:
        """Wait until fewer than two held probes are stalled, or the recheck interval ends.

        A probe started on this loop is awaited through its future. One left by
        an earlier loop cannot settle its future here, so while one is counted
        the wait is cut into ``_HELD_STALL_POLL_S`` slices and its thread is
        looked at after each (#3263).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _HELD_RECHECK_INTERVAL_S
        while True:
            self._prune_stalled_probes()
            remaining = deadline - loop.time()
            if len(self._stalled_probes) < 2 or remaining <= 0:
                return
            waitable = {
                probe
                for probe in self._stalled_probes
                if probe.get_loop() is loop and not probe.done()
            }
            if len(waitable) < len(self._stalled_probes):
                remaining = min(remaining, _HELD_STALL_POLL_S)
            if waitable:
                await asyncio.wait(waitable, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            else:
                await asyncio.sleep(remaining)

    async def _recheck_held_loop(self) -> None:
        from memtomem.storage.orphan_detect import RetainRule

        storage = getattr(self._engine, "_storage", None)
        if storage is None:
            return
        getter = (
            getattr(storage, "get_held_sources", None)
            if hasattr(type(storage), "get_held_sources")
            else None
        )
        if getter is None:
            return
        pending_getter = (
            getattr(storage, "get_pending_source_checks", None)
            if hasattr(type(storage), "get_pending_source_checks")
            else None
        )
        startup_remaining: int | None = None
        while True:
            try:
                held = await getter()
                pending_checks: set[Path] = set()
                # A failed post-event settle can leave a path pending without
                # a held row. Recheck it here as well so recovery does not
                # depend on another watcher event or a process restart.
                if pending_getter is not None:
                    pending_checks = set(await pending_getter())
                    held = list(dict.fromkeys([*held, *pending_checks]))
                if startup_remaining is None:
                    startup_remaining = len(held)
                else:
                    # Another process may have released the remaining paths
                    # since our last batch. Never spin on an empty list with
                    # a stale startup counter.
                    startup_remaining = min(startup_remaining, len(held))
                # Prepared per pass, so a retain dir added by hot reload brings
                # its held archives back on the next pass (#2833).
                rule = (
                    await asyncio.to_thread(RetainRule.prepare, self._config)
                    if self._config.retain_missing_dirs
                    else RetainRule()
                )
                if held:
                    batch = [
                        held[(self._held_cursor + i) % len(held)]
                        for i in range(min(len(held), _HELD_RECHECK_BATCH))
                    ]
                    processed = 0
                    stalled = False
                    for path in batch:
                        self._prune_stalled_probes()
                        if len(self._stalled_probes) >= 2:
                            logger.warning(
                                "Held-source probes stalled; waiting before further checks"
                            )
                            stalled = True
                            break
                        processed += 1
                        probe, thread = _start_held_probe(path)
                        self._stalled_probes[probe] = thread
                        probe.add_done_callback(self._forget_probe)
                        try:
                            state, is_link = await asyncio.wait_for(
                                asyncio.shield(probe), timeout=_HELD_PROBE_TIMEOUT_S
                            )
                        except TimeoutError:
                            logger.warning("Held-source probe timed out: %s", path)
                            # It is already held. A second path normalization
                            # here could block the event loop on the same mount.
                            continue
                        if state == "present":
                            from memtomem.indexing.engine import PrivacyRejection

                            try:
                                if is_under_any_root(path, self._config.all_index_roots()):
                                    # ``index_file`` resolves the key and indexes
                                    # the file it now names, so a key that moved
                                    # is held as stored first. Before the index,
                                    # so a target that fails cannot leave the key
                                    # pending (#2878).
                                    if await asyncio.to_thread(stored_key_moved, str(path)):
                                        if await storage.hold_source(
                                            path, RELINKED_HOLD, as_stored=True
                                        ):
                                            if self._search_pipeline is not None:
                                                self._search_pipeline.invalidate_cache()
                                    stats = await self._engine.index_file(
                                        path, path_scope="explicit"
                                    )
                                    self._invalidate_if_mutated(stats)
                                    if not await storage.is_source_held(path):
                                        self._recheck_wakeup.set()
                                else:
                                    # A root removed without a chunk sweep must
                                    # not be reindexed by a late watcher event.
                                    # Its existing rows may become visible again
                                    # once the source is positively present —
                                    # unless its content was what held it.
                                    if await storage.release_source_hold(
                                        path, validated=False, as_stored=True
                                    ):
                                        if self._search_pipeline is not None:
                                            self._search_pipeline.invalidate_cache()
                                        self._recheck_wakeup.set()
                            except PrivacyRejection:
                                # Still refused: the engine kept the hold.
                                # Expected until the file is fixed, not a fault.
                                logger.debug("Held source still redaction-blocked: %s", path)
                            except Exception:
                                logger.exception("Could not restore held source %s", path)
                        elif state == "missing" and not is_link and rule.retains_key(str(path)):
                            # An archive the user chose to keep: lift the absence
                            # hold. A dangling link is not an absent file: the path
                            # was replaced, so it stays hidden (#2904). A refused one (redaction, unavailable) stays
                            # held and must not wake the loop again.
                            try:
                                if await storage.release_absence_hold(str(path)):
                                    if self._search_pipeline is not None:
                                        self._search_pipeline.invalidate_cache()
                                    self._recheck_wakeup.set()
                                elif path in pending_checks:
                                    await storage.hold_source(
                                        path, "watch_reindex_unresolved", as_stored=True
                                    )
                            except Exception:
                                logger.exception("Could not show retained source %s", path)
                        elif path in pending_checks:
                            # A failed event settle may have left only a pending
                            # journal row. Turn it into a durable hold now.
                            try:
                                await storage.hold_source(
                                    path, "watch_reindex_unresolved", as_stored=True
                                )
                            except Exception:
                                logger.exception("Could not settle pending source %s", path)
                        # Missing/unavailable held paths remain held as they are.
                    self._held_cursor = (self._held_cursor + processed) % len(held)
                    startup_remaining = max(0, startup_remaining - processed)
                if held and stalled:
                    await self._wait_for_a_stalled_probe()
                elif startup_remaining:
                    await asyncio.sleep(0)
                else:
                    try:
                        await asyncio.wait_for(
                            self._recheck_wakeup.wait(), timeout=_HELD_RECHECK_INTERVAL_S
                        )
                    except TimeoutError:
                        pass
                    self._recheck_wakeup.clear()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Held-source recheck failed; retrying")
                try:
                    await asyncio.wait_for(
                        self._recheck_wakeup.wait(), timeout=_HELD_RECHECK_INTERVAL_S
                    )
                except TimeoutError:
                    pass
                self._recheck_wakeup.clear()

    async def reconfigure(self, config: IndexingConfig) -> None:
        """Reconcile live watchdog roots after a successful config change."""
        async with self._lifecycle_lock_for_loop():
            observer = self._observer
            handler = self._handler
            if observer is None or handler is None:
                self._config = config
                self._recheck_wakeup.set()
                return

            root_ids = _watch_root_identities(
                resolve_path(Path(path).expanduser()) for path in config.all_index_roots()
            )
            desired = {path for path, identity in root_ids.items() if identity is not None}
            desired_backend = effective_watcher_backend(config)
            current_backend = self._observer_backend or effective_watcher_backend(self._config)
            if desired_backend != current_backend:
                live = _live_watches(observer)
                recovered = {
                    path
                    for path in desired & self._watch_root_ids.keys()
                    if self._watches.get(path) not in live
                    or self._watch_root_ids[path] != root_ids[path]
                }
                # Watchdog cannot change an Observer's implementation in place.
                # Build and start the replacement first so a construction or
                # scheduling failure leaves the old observer fully operational.
                active_extensions = self._active_extensions(config)
                replacement = _create_observer(config)
                if isinstance(replacement, _FilteredPollingObserver):
                    replacement.set_supported_extensions(active_extensions)
                replacement_watches: dict[str, ObservedWatch] = {}
                try:
                    for path in sorted(desired):
                        replacement_watches[path] = replacement.schedule(
                            handler, path, recursive=True
                        )
                    replacement.start()
                except BaseException:
                    # ``start`` can fail after partially starting its thread.
                    # Best-effort cleanup must not mask the original failure.
                    try:
                        replacement.stop()
                        if replacement.is_alive():
                            replacement.join()
                    except Exception:
                        logger.warning(
                            "Failed to clean up replacement file watcher",
                            exc_info=True,
                        )
                    raise

                try:
                    observer.stop()
                    observer.join()
                except BaseException:
                    # Preserve the old published observer/config on failure and
                    # avoid leaking the successfully started replacement.
                    try:
                        replacement.stop()
                        replacement.join()
                    except Exception:
                        logger.warning(
                            "Failed to clean up replacement file watcher",
                            exc_info=True,
                        )
                    raise

                self._observer = replacement
                self._observer_backend = desired_backend
                self._watches = replacement_watches
                self._watch_root_ids = root_ids
                for path in recovered:
                    self._rescan_due.setdefault(Path(path), 0)
                handler._supported = active_extensions
                self._config = config
                self._recheck_wakeup.set()
                logger.info("File watcher backend changed to: %s", desired_backend)
                return

            current = set(self._watches)
            added: list[str] = []
            removed: list[str] = []
            try:
                for path in sorted(desired - current):
                    watch = observer.schedule(handler, path, recursive=True)
                    self._watches[path] = watch
                    added.append(path)
                for path in sorted(current - desired):
                    observer.unschedule(self._watches[path])
                    self._watches.pop(path)
                    removed.append(path)
            except Exception:
                for path in added:
                    rollback_watch = self._watches.pop(path, None)
                    if rollback_watch is not None:
                        try:
                            observer.unschedule(rollback_watch)
                        except Exception:
                            logger.debug("Failed to rollback watcher schedule", exc_info=True)
                for path in removed:
                    try:
                        self._watches[path] = observer.schedule(handler, path, recursive=True)
                    except Exception:
                        logger.error("Failed to restore watcher during rollback: %s", path)
                raise
            # Keep the identity of surviving watches as taken at registration.
            # A new stat here must not hide a replacement from the recovery loop.
            for path in current & desired:
                root_ids[path] = self._watch_root_ids.get(path, root_ids[path])
            for path in added:
                if path in self._watch_root_ids:
                    self._rescan_due.setdefault(Path(path), 0)
            self._watch_root_ids = root_ids
            handler._supported = self._active_extensions(config)
            if isinstance(observer, _FilteredPollingObserver):
                observer.set_supported_extensions(handler._supported)
            self._config = config
            self._recheck_wakeup.set()

    def rebind(
        self,
        index_engine: IndexEngine,
        search_pipeline: SearchPipeline | None,
    ) -> None:
        """Point future events at a freshly swapped engine/pipeline pair.

        A component swap (``mem_embedding_reset(mode="revert_to_stored")``)
        replaces ``Components.index_engine`` / ``search_pipeline``, but this
        watcher captured the originals at construction — without a rebind
        every subsequent auto-reindex runs through the retired engine and its
        retired embedder, and ``_invalidate_if_mutated`` drops the cache of a
        pipeline nobody queries anymore. An event already being processed
        finishes on the engine it started with; only future events see the
        new pair.
        """
        self._engine = index_engine
        self._search_pipeline = search_pipeline

    async def stop(self) -> None:
        """Stop the observer and the processor task, clearing their handles."""
        async with self._lifecycle_lock_for_loop():
            interrupted: asyncio.CancelledError | None = None
            if self._task is not None:
                # First, before anything that can be cancelled or cut off: the
                # final flush may be cancelled while it waits on a file's lock,
                # and the host may kill the process meanwhile. The flush drops
                # what it settles. A cancellation that arrives during the record
                # is raised once the rest of the shutdown has run.
                _, interrupted = await settle_shielded_result(
                    asyncio.create_task(self._record_unsettled()),
                    what="recording deferred edits",
                )
            background = [
                self._pending_replay_task,
                self._deferred_replay_task,
                self._held_recheck_task,
                self._watch_root_task,
                self._relink_scan_task,
            ]
            for task in background:
                if task is not None:
                    task.cancel()
            if any(task is not None for task in background):
                await asyncio.gather(
                    *(task for task in background if task is not None), return_exceptions=True
                )
            self._pending_replay_task = None
            self._deferred_replay_task = None
            self._held_recheck_task = None
            self._watch_root_task = None
            self._relink_scan_task = None
            if self._backfill_task is not None and not self._backfill_task.done():
                # Cancel — the backfill walk can take a while on large trees and
                # we don't want shutdown to block on it.
                self._backfill_task.cancel()
                try:
                    await self._backfill_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.warning("Startup backfill task error during stop: %s", exc)
            if self._task is not None:
                # Signal graceful shutdown — flush pending before exit
                try:
                    self._queue.put_nowait(_STOP_SENTINEL)
                except asyncio.QueueFull:
                    logger.warning("File watcher queue full; could not signal graceful shutdown")
                try:
                    await asyncio.wait_for(self._task, timeout=_STOP_FLUSH_TIMEOUT_S)
                except (TimeoutError, asyncio.CancelledError):
                    self._task.cancel()
                    try:
                        await self._task
                    except asyncio.CancelledError:
                        pass
            unfinished = sorted({*self._rescan_due, *filter(None, [self._rescanning])})
            if unfinished:
                logger.warning(
                    "File watcher stopped before rescanning %s; "
                    "run `mm index <root>` on each to pick up changes it missed. "
                    "A file deleted meanwhile is not purged while its path stays missing: "
                    "review such files with `mm gc orphan-sources`, and add `--apply` only "
                    "once the deletions are confirmed",
                    ", ".join(str(r) for r in unfinished),
                )
            if self._observer:
                self._observer.stop()
                # Only join a thread that actually started. An observer whose
                # ``start`` failed part-way has stopped emitters but no
                # dispatcher thread, and watchdog raises ``RuntimeError:
                # cannot join thread before it is started`` for that — which
                # would reach the failed-start cleanup as a stop that failed
                # and bar the retry over a watcher holding nothing. Same guard
                # the replacement-observer cleanup in ``reconfigure`` uses.
                if self._observer.is_alive():
                    self._observer.join()
            self._observer = None
            self._observer_backend = None
            self._handler = None
            self._watches.clear()
            self._watch_root_ids.clear()
            self._task = None
            self._backfill_task = None
            if self._failed_observer is not None:
                # Last, so everything above is already released when this
                # raises. Cleared only once it stops: on a raise the handle
                # stays, and ``start`` keeps refusing.
                _stop_observer(self._failed_observer)
                self._failed_observer = None
            if interrupted is not None:
                raise interrupted

    async def _backfill_existing(self, dirs: list[Path]) -> None:
        """Index pre-existing files the observer can't see.

        The watchdog observer only fires on change events from the moment
        it's scheduled, so files that landed while the server was down (or
        before the dir was added to ``memory_dirs``) are invisible to it.
        This walks each watched dir once at startup and lets
        ``IndexEngine.index_path`` decide what's new — already-indexed
        files are skipped via content-hash dedup, so the cost is bounded
        by the changed-file count rather than the total tree size on
        every restart.

        Per-dir errors are logged and don't abort siblings. Retryable
        failures — the typed ``RetryableError`` the namespace-preservation
        prepass raises before any write (issue #2018), and per-file entries
        in ``stats.retryable_errors`` — get a bounded per-root re-walk with
        backoff instead of the log-and-continue that permanent failures get
        (issue #2021). ``NamespaceResolutionError``'s contract is that the
        watcher re-queues rather than drops; before this the per-file event
        path kept that promise and this entry point did not.

        Logs a single ``Startup backfill: walking N memory_dir(s)...``
        line at the start so opt-in users can tell whether the (potentially
        slow) walk is running or already finished — without this the only
        backfill-related logs were per-dir summary lines, and a quiet log
        looks identical to a hung server (the same UX failure mode that
        killed the PR #295 silent startup scan).
        """
        logger.info("Startup backfill: walking %d memory_dir(s)...", len(dirs))
        total_indexed = 0
        for d in dirs:
            total_indexed += await self._backfill_one_dir(d)
        logger.info("Startup backfill complete: %d new chunks indexed", total_indexed)

    async def _backfill_one_dir(self, d: Path) -> int:
        """Walk one root, retrying retryable failures; return chunks indexed.

        Indexed counts accumulate across attempts without double-counting:
        a re-walk skips already-upserted chunks via the content-hash dedup,
        so each attempt's ``indexed_chunks`` covers only what that attempt
        actually wrote.

        ``reported`` carries the permanent failures and blocked paths already
        named for this root, so a retryable file sharing the root with a
        permanently broken one doesn't reprint the broken one's warning once
        per attempt — the retry is for the retryable file, not for it.
        """
        indexed = 0
        reported: set[str] = set()
        for attempt in range(1, _BACKFILL_MAX_ATTEMPTS + 1):
            try:
                stats = await self._engine.index_path(d, recursive=True)
            except asyncio.CancelledError:
                raise
            except RetryableError as exc:
                # The pre-write namespace prepass failed the whole run before
                # any durable write (issue #2018) — nothing was indexed, so a
                # re-walk retries every file, not a partial remainder.
                if attempt < _BACKFILL_MAX_ATTEMPTS:
                    delay = _BACKFILL_RETRY_BASE_S * 2 ** (attempt - 1)
                    logger.warning(
                        "Startup backfill %s: retryable failure (%s); "
                        "retrying in %.0fs (attempt %d/%d)",
                        d,
                        exc,
                        delay,
                        attempt,
                        _BACKFILL_MAX_ATTEMPTS,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error(
                    "Startup backfill failed for %s after %d attempt(s): %s",
                    d,
                    attempt,
                    exc,
                )
                return indexed
            except Exception as exc:
                logger.error("Startup backfill failed for %s: %s", d, exc)
                return indexed

            indexed += stats.indexed_chunks
            # Per attempt, not once at the end: a retry that later fails must
            # not swallow the writes an earlier attempt already committed.
            self._invalidate_if_mutated(stats)
            self._log_backfill_stats(d, stats, reported)
            if not stats.retryable_errors:
                return indexed
            if attempt < _BACKFILL_MAX_ATTEMPTS:
                delay = _BACKFILL_RETRY_BASE_S * 2 ** (attempt - 1)
                logger.warning(
                    "Startup backfill %s: %d file(s) failed retryably; "
                    "retrying in %.0fs (attempt %d/%d): %s",
                    d,
                    len(stats.retryable_errors),
                    delay,
                    attempt,
                    _BACKFILL_MAX_ATTEMPTS,
                    "; ".join(stats.retryable_errors),
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    "Startup backfill %s: %d file(s) still failing retryably "
                    "after %d attempt(s): %s",
                    d,
                    len(stats.retryable_errors),
                    attempt,
                    "; ".join(stats.retryable_errors),
                )
        return indexed

    def _log_backfill_stats(
        self,
        d: Path,
        stats: IndexingStats,
        reported: set[str],
        label: str = "Startup backfill",
        *,
        always_summarize: bool = False,
    ) -> None:
        """Per-attempt summary lines for one root's walk.

        ``reported`` accumulates the blocked paths and permanent errors this
        root has already named, so a re-walk driven by a *retryable* file
        doesn't reprint them (issue #2021). Mutated in place — the caller
        keeps one set per root. ``label`` names the walk: the startup
        backfill, or the rescan after a queue overflow. ``always_summarize``
        logs the counts even for a walk that changed nothing, so a rescan
        always leaves a completion record.
        """
        blocked_paths = [p for p in stats.blocked_paths if p not in reported]
        if blocked_paths:
            # ADR-0006 PR-A: secret-bearing files skipped during
            # backfill — name them so the log is actionable.
            reported.update(blocked_paths)
            logger.warning(
                "%s %s: %d file(s) blocked by redaction guard: %s",
                label,
                d,
                len(blocked_paths),
                ", ".join(blocked_paths),
            )
        # Retryable entries get their own retry-status line in
        # ``_backfill_one_dir``; repeating them here would log the same
        # failure twice per attempt at two different severities.
        retryable = set(stats.retryable_errors)
        other_errors = [
            e
            for e in stats.errors
            if "redaction_blocked" not in e and e not in retryable and e not in reported
        ]
        if other_errors:
            reported.update(other_errors)
            # Non-redaction per-file failures/skips (too-large, binary,
            # backend errors) — previously dropped. One aggregated line
            # per dir bounds the per-restart log noise.
            logger.warning(
                "%s %s: %d file(s) skipped or failed: %s",
                label,
                d,
                len(other_errors),
                "; ".join(other_errors),
            )
        if always_summarize or stats.indexed_chunks or stats.deleted_chunks:
            logger.info(
                "%s %s: indexed=%d skipped=%d deleted=%d",
                label,
                d,
                stats.indexed_chunks,
                stats.skipped_chunks,
                stats.deleted_chunks,
            )

    async def _process_events(self) -> None:
        """Consume changed file paths with batch debouncing.

        Collects changed files into a set.  When no new events arrive for
        ``_debounce_s`` seconds, all accumulated files are reindexed in a
        single batch before the set is cleared. A root marked by a queue
        overflow is rescanned at the same point, after the batch (#2530), and
        its dropped paths join ``pending`` for the next window (#2532).
        """
        pending: set[Path] = set()
        self._pending = pending
        loop = asyncio.get_running_loop()
        first: float | None = None
        last = loop.time()
        # Backoff deadlines are per-run scheduling state, not durable facts. A
        # stop()/start() cycle starts a fresh observer and a fresh queue, so a
        # deadline left over from the previous run would delay the new run's
        # first flush for a file nobody has failed to index yet.
        self._retry_after.clear()
        self._retry_attempts.clear()
        self._stats_retry_attempts.clear()
        while True:
            now = loop.time()
            timeout = self._debounce_s
            if pending and first is not None:
                timeout = min(last + self._debounce_s, first + self._max_wait_s) - now
                blocked = [
                    deadline
                    for path in pending
                    if (deadline := self._retry_after.get(path, 0.0)) > now
                ]
                if len(blocked) == len(pending) and not self._rescan_due:
                    # Every pending path is inside its retry backoff, so no
                    # flush can happen at the debounce/max-wait deadline. Sleep
                    # to the earliest expiry instead of waking on each tick and
                    # finding nothing to do. A due rescan is work that no
                    # backoff covers, so it keeps the debounce deadline.
                    timeout = max(timeout, min(blocked) - now)
            try:
                # Check the deadline before consuming another queued event: a
                # continuously nonempty queue must not starve the maximum wait.
                if timeout <= 0:
                    raise TimeoutError
                file_path = await asyncio.wait_for(self._queue.get(), timeout=timeout)
                if file_path == _STOP_SENTINEL:
                    # Rescan first: it adds the dropped paths to ``pending``,
                    # so the final flush replays them too (#2532).
                    if self._rescan_due:
                        await self._rescan_overflowed_roots(pending)
                    if pending:
                        await self._flush_batch(pending)
                    return
                if first is None:
                    first = loop.time()
                last = loop.time()
                pending.add(file_path)
                # A new edit must not inherit an old generation's backoff.
                self._retry_after.pop(file_path, None)
                self._retry_attempts.pop(file_path, None)
                self._stats_retry_attempts.pop(file_path, None)
            except TimeoutError:
                now = loop.time()
                ready = {p for p in pending if self._retry_after.get(p, 0) <= now}
                if not ready and not self._rescan_due:
                    # Every pending path is still inside its retry backoff,
                    # so there is nothing to flush. Returning to the top
                    # (rather than calling ``_flush_batch`` with an empty set
                    # and rewriting the window bookkeeping) lets the timeout
                    # computed above sleep until the earliest backoff
                    # expires, instead of waking once per debounce interval
                    # to discover the same thing. The deadlines are left
                    # untouched because no work was attempted.
                    continue
                if ready:
                    retry = await self._flush_batch(ready)
                    for path in ready - retry:
                        self._retry_attempts.pop(path, None)
                        self._retry_after.pop(path, None)
                        self._stats_retry_attempts.pop(path, None)
                    for path in retry:
                        attempts = min(self._retry_attempts.get(path, 0) + 1, 5)
                        self._retry_attempts[path] = attempts
                        self._retry_after[path] = loop.time() + min(
                            30, 2**attempts
                        ) * random.uniform(0.8, 1.2)  # nosec B311 - scheduling jitter only
                    pending -= ready
                    pending |= retry
                if self._rescan_due:
                    await self._rescan_overflowed_roots(pending)
                first = loop.time() if pending else None
                last = loop.time()

    async def _rescan_overflowed_roots(self, pending: set[Path]) -> None:
        """Walk roots after a queue overflow (#2530) or a restored watch (#2857).

        Each root is taken off ``_rescan_due`` as its walk starts, so drops
        during the walk mark it again for the next window: the walk may
        already have passed those files. A root no longer configured is
        skipped, the same rule ``_reindex`` applies to single paths. A
        retryable failure marks the root again, up to
        ``_BACKFILL_MAX_ATTEMPTS`` walks; the debounce interval is the
        backoff.

        A walk only visits files that exist, so the root's dropped paths are
        also added to *pending*, before the walk and whatever its outcome, and
        replayed as the events they were (#2532). That is what holds a
        dropped delete or a move's source: ``index_file`` decides, as it does
        for a delivered event. A path that still exists is indexed again,
        after the walk.
        """
        for root in list(self._rescan_due):
            drops = self._rescan_due.pop(root)
            dropped = self._dropped_paths.pop(root, set())
            # Per root, not once per pass: a reconfigure can remove a root
            # while an earlier root's walk is awaited.
            if root not in self._configured_roots():
                self._rescan_attempts.pop(root, None)
                logger.info("Skipped rescan of %s: no longer a configured root", root)
                continue
            for path in dropped:
                # A replayed event is a new event: no inherited backoff.
                self._retry_after.pop(path, None)
                self._retry_attempts.pop(path, None)
                self._stats_retry_attempts.pop(path, None)
            pending |= dropped
            attempt = self._rescan_attempts.get(root, 0) + 1
            self._rescanning = root
            # Left set if this is cancelled, so ``stop`` can name the root.
            failure = await self._rescan_root(root, drops, len(dropped))
            self._rescanning = None
            if failure is None:
                self._rescan_attempts.pop(root, None)
            elif attempt < _BACKFILL_MAX_ATTEMPTS:
                self._rescan_attempts[root] = attempt
                self._rescan_due[root] = self._rescan_due.get(root, 0) + drops
                logger.warning(
                    "Rescan of %s failed retryably (%s); retrying next window (attempt %d/%d)",
                    root,
                    failure,
                    attempt,
                    _BACKFILL_MAX_ATTEMPTS,
                )
            else:
                self._rescan_attempts.pop(root, None)
                logger.error(
                    "Rescan of %s still failing after %d attempt(s): %s; "
                    "run `mm index %s` to pick up changes the watcher missed",
                    root,
                    attempt,
                    failure,
                    root,
                )

    async def _rescan_root(self, root: Path, drops: int, replayed: int) -> str | None:
        """Walk *root* once; return the retryable failure, else ``None``.

        A permanent failure is logged here and returns ``None``: walking the
        root again would fail the same way.
        """
        if drops:
            logger.info(
                "Rescanning %s after %d dropped watcher event(s); "
                "queued %d dropped path(s) for reindex",
                root,
                drops,
                replayed,
            )
        else:
            logger.info("Rescanning %s after file watching resumed", root)
        try:
            stats = await self._engine.index_path(root, recursive=True)
        except RetryableError as exc:
            return str(exc)
        except Exception as exc:
            logger.error(
                "Rescan failed for %s: %s; run `mm index %s` to pick up changes the watcher missed",
                root,
                exc,
                root,
            )
            return None
        self._invalidate_if_mutated(stats)
        self._log_backfill_stats(root, stats, set(), label="Watcher rescan", always_summarize=True)
        if stats.retryable_errors:
            return "; ".join(stats.retryable_errors)
        return None

    async def _flush_batch(self, pending: set[Path]) -> set[Path]:
        """Reindex every file in *pending*; return the set to retry next window.

        ``_reindex`` returns a path when its sidecar acquire timed out (a CRUD
        span or ``memory-migrate`` held the file past the budget), when the pass
        reported ``stats.retryable_errors`` (#4218), or for the other transient
        reasons it lists, and ``None`` otherwise. Timed-out paths are re-queued
        by merging them back into the in-memory ``pending`` set — NOT by
        ``put_nowait`` onto the bounded watchdog queue, which drops under
        pressure and would silently lose the event (#1587). The next
        ``_debounce_s`` timeout is the natural retry backoff.

        The paths to retry are also recorded in the store, so a restart does not
        lose them (#4047). Only a pass that left the index current for the file
        deletes its row; after any other outcome the next start tries it again.
        """
        batch = list(pending)
        tokens = {p: self._deferred_tokens[p] for p in batch if p in self._deferred_tokens}
        current: set[Path] = set()
        results = await asyncio.gather(
            *(self._reindex(p, current) for p in batch),
            return_exceptions=True,
        )
        retry: set[Path] = set()
        for path, result in zip(batch, results):
            if isinstance(result, Path):
                retry.add(result)
            elif isinstance(result, BaseException) and not isinstance(result, Exception):
                # Re-raise CancelledError / KeyboardInterrupt / SystemExit —
                # ``return_exceptions=True`` captured them but they must not be
                # swallowed as an ordinary reindex failure.
                raise result
        current -= retry
        await self._write_deferred(retry, {p: t for p, t in tokens.items() if p in current})
        return retry

    async def _hold_relinked_leaf(self, file_path: Path) -> bool:
        """Hold the rows stored under ``file_path`` once that file is a symlink (#2878).

        ``index_file`` resolves the link and indexes its target, so the rows
        stored under the leaf's own key would stay searchable while the path
        presents another file. The key is the one the store wrote for the leaf
        when it was a regular file: its resolved parent plus its name. Only the
        leaf counts. A parent that became a link resolves to its new location
        here, which names no stored key, so a moved folder is left alone.

        Returns ``False`` only when the hold was attempted and failed: with no
        journaled delete, nothing else would hide those rows, so the caller
        retries the path.
        """
        storage = getattr(self._engine, "_storage", None)
        if storage is None or not hasattr(type(storage), "hold_source"):
            return True

        def leaf_key() -> str | None:
            try:
                if not file_path.is_symlink():
                    return None
                return fold_path_form(str(resolve_path(file_path.parent) / file_path.name))
            except OSError:
                return None

        key = await asyncio.to_thread(leaf_key)
        if key is None:
            return True
        try:
            # The link check above awaited, so another task may own the writer;
            # wait for it rather than be refused (#3181).
            async with storage.transaction(wait=WRITER_WAIT_S):
                held = await storage.hold_source(Path(key), RELINKED_HOLD, as_stored=True)
            if held:
                logger.info("Held a source that is now a symlink: %s", file_path.name)
                if self._search_pipeline is not None:
                    self._search_pipeline.invalidate_cache()
        except Exception:
            logger.exception("Could not hold relinked source %s", file_path)
            return False
        return True

    async def _reindex(self, file_path: Path, current: set[Path] | None = None) -> Path | None:
        """Reindex one changed file. Returns ``file_path`` when the reindex
        timed out acquiring the file's cross-process sidecar, or was refused by
        the redaction guard without its older chunks being held, or is now a
        symlink whose own chunks could not be held, or became one while it was
        being indexed, or when the pass returned with ``stats.retryable_errors``
        set (so the caller can retry it next window), else ``None``.

        ``stats.retryable_errors`` is how ``index_file`` reports a retryable
        embedding failure (nothing written) or a retryable failure of the AI
        summary refresh after the chunks were committed (#4218). Both are
        retried, up to ``_BACKFILL_MAX_ATTEMPTS`` passes per path, the bound
        the startup backfill and the overflow rescan apply to the same field;
        a new event for the path starts the count again. The pass that reaches
        the bound returns ``None`` and is taken out of ``current``, so its
        ``deferred_reindexes`` row, written on an earlier attempt, is left for
        the next start to replay. If that pass's relink hold failed too, the
        path is still returned, and later passes retry only the hold.

        A path no longer contained in any configured root is dropped. Events are
        collected before a flush and ``reconfigure`` leaves them alone, so a file
        edited just before its root was removed would otherwise be indexed again
        after the remove swept its chunks (#2528). ``index_file`` cannot do this
        check itself: its default scope never asks about an existing file, and
        other callers index outside the roots on purpose. This is containment
        only. Suffix, exclude and worktree filtering stay with the event handler
        and the engine. It is also a check, not a lock: a flush that passed it
        before the root was removed can still write afterwards.

        ``current`` collects the path when the pass left the index current for
        the file it read. ``None`` as the return value does not say that: it
        also covers a failure that is logged and dropped.
        """
        from memtomem.indexing.engine import PrivacyRejection, SourceRelinkedError

        if not is_under_any_root(file_path, self._config.all_index_roots()):
            logger.info("Skipped auto-reindex for %s: not under a configured root", file_path.name)
            storage = getattr(self._engine, "_storage", None)
            if storage is not None and hasattr(type(storage), "is_source_held"):
                # The observer journals a delete before it reaches this gate.
                # Move that pending row into the held recheck path; otherwise
                # every restart replays and drops the same pending path.
                # ``file_path`` is an event path, not a stored key, so it is
                # normalised the way the store keyed it.
                try:
                    if await storage.is_source_held(Path(norm_path(file_path))):
                        await storage.hold_source(file_path, "watch_root_removed")
                except Exception:
                    logger.exception("Could not settle watcher check outside roots: %s", file_path)
            return None

        relink_settled = await self._hold_relinked_leaf(file_path)
        try:
            if self._stats_retry_attempts.get(file_path, 0) >= _BACKFILL_MAX_ATTEMPTS:
                # The bound was reached on a pass whose relink hold had also
                # failed, so only the hold is retried: indexing again would
                # call the embedding provider past the bound.
                if not relink_settled:
                    return file_path
                self._stats_retry_attempts.pop(file_path, None)
                return None
            stats = await self._engine.index_file(file_path)
            self._invalidate_if_mutated(stats)
            if current is not None and getattr(stats, "current_files", False):
                current.add(file_path)
            retryable = tuple(getattr(stats, "retryable_errors", ()))
            if retryable:
                attempt = self._stats_retry_attempts.get(file_path, 0) + 1
                if attempt < _BACKFILL_MAX_ATTEMPTS:
                    self._stats_retry_attempts[file_path] = attempt
                    logger.warning(
                        "Auto-reindex deferred for %s: %s; will retry (attempt %d/%d)",
                        file_path.name,
                        "; ".join(retryable),
                        attempt,
                        _BACKFILL_MAX_ATTEMPTS,
                    )
                    return file_path
                if current is not None:
                    current.discard(file_path)
                logger.error(
                    "Auto-reindex of %s still failing retryably after %d attempt(s): %s; "
                    "it is retried at the next start if it was recorded, or run `mm index -- %s`",
                    file_path.name,
                    attempt,
                    "; ".join(retryable),
                    _hint_quote(file_path),
                )
                if not relink_settled:
                    self._stats_retry_attempts[file_path] = attempt
                    return file_path
                self._stats_retry_attempts.pop(file_path, None)
                return None
            self._stats_retry_attempts.pop(file_path, None)
            if (
                stats.mutated
                and not stats.deleted_chunks
                and not stats.indexed_chunks
                and not file_path.exists()
            ):
                logger.info(
                    "Held unavailable source outside search: %s",
                    file_path.name,
                )
            else:
                logger.info(
                    "Auto-reindexed %s: indexed=%d skipped=%d deleted=%d",
                    file_path.name,
                    stats.indexed_chunks,
                    stats.skipped_chunks,
                    stats.deleted_chunks,
                )
        except PrivacyRejection as exc:
            # ADR-0006 PR-A: a watched file gained secret-class content; it is
            # left un-indexed (not a failure — the boundary is doing its job).
            logger.warning(
                "Auto-reindex blocked by redaction guard for %s: %d hit(s)",
                file_path.name,
                exc.hit_count,
            )
            if exc.held is False:
                # Its older chunks could not be hidden (#2629). Retry next
                # debounce window rather than leave them served.
                return file_path
        except TimeoutError:
            # #1587: a CRUD span or ``memory-migrate`` held this file's sidecar
            # past the bounded acquire budget. The change is NOT lost — return
            # the path so ``_process_events`` retries it next debounce window
            # (the debounce interval is the natural backoff). Warn, not error:
            # this is expected contention, not a failure.
            logger.warning(
                "Auto-reindex deferred for %s: file locked by another writer; will retry",
                file_path.name,
            )
            return file_path
        except NamespaceResolutionError as exc:
            # Issue #2005: the engine refuses to re-resolve a namespace it
            # could not read the stored one for, rather than silently moving
            # the file's chunks. That refusal is transient by nature, so it
            # gets the retry path rather than the drop path — swallowing it
            # would leave the edit unindexed until something else touched the
            # file.
            logger.warning("Auto-reindex deferred for %s: %s; will retry", file_path.name, exc)
            return file_path
        except SourceRelinkedError as exc:
            # The path became a link to another source while the index awaited,
            # and the index wrote nothing (#3180). The retry holds the leaf's
            # own rows (``_hold_relinked_leaf``) before indexing through the link.
            logger.warning("Auto-reindex deferred for %s: %s", file_path.name, exc)
            return file_path
        except ProjectDirUnavailable as exc:
            # A registered project directory is a symlink loop (#3987), so the
            # file's scope cannot be judged. Repairing the link ends it; the
            # edit stays pending until then instead of being dropped.
            logger.warning("Auto-reindex deferred for %s: %s; will retry", file_path.name, exc)
            return file_path
        except Exception as exc:
            logger.error("Auto-reindex failed for %s: %s", file_path, exc)
        finally:
            # Unsupported, excluded, unreadable and failed files may return
            # without releasing a journaled delete. Keep them hidden and let
            # the periodic held-source probe retry after the source recovers.
            # Whether the delete is still pending is read on the writer, in the
            # transaction that holds: a pool snapshot can predate the release
            # this reindex just committed (#3228).
            storage = getattr(self._engine, "_storage", None)
            if storage is not None and hasattr(type(storage), "hold_pending_source"):
                try:
                    if await storage.hold_pending_source(file_path, "watch_reindex_unresolved"):
                        self._recheck_wakeup.set()
                except Exception:
                    logger.exception("Could not settle watcher check after reindex: %s", file_path)
        return None if relink_settled else file_path


class WatcherResumer:
    """Starts a watcher a degraded startup left stopped, and remembers how it went.

    Both server surfaces come here once an embedding reset has cleared the
    mismatch: the MCP server through ``AppContext.recover_from_degraded`` and
    ``mm web`` through ``POST /api/embedding-reset`` (#2181, #2188). They
    construct and hold the watcher differently, but the start and its failure
    policy are the same — and having been written twice is how ``mm web`` came
    to have no recovery at all.

    The state lives on this object rather than being returned, because the one
    case that matters most cannot return: a cancellation arriving mid-start
    unwinds through here, and the caller must still learn that the instance is
    barred before the exception carries it away.

    ``can_retry`` is about the *instance*, not the failure: unlike the
    schedulers, a watcher is reused across attempts, and ``stop`` clears its
    observer and task handles only on the way out. So a start that fails and
    then cannot be stopped leaves both live where a later ``start`` would
    overwrite them, and nothing would ever stop what the first attempt left
    running. Refusing the retry is what keeps shutdown able to.
    """

    def __init__(
        self,
        watcher: FileWatcher | None,
        *,
        started: bool = False,
        can_retry: bool = True,
    ) -> None:
        self._watcher = watcher
        self.started = started
        self.can_retry = can_retry

    async def resume(self) -> bool:
        """Start the watcher if it is stopped and startable; ``True`` if running.

        A failure is reported, never raised. The recovery the user asked for —
        a working index — has already happened by the time this runs, and
        losing auto-indexing must not turn a successful reset into a failed
        call. Idempotent: an already-started watcher is left alone, so a second
        reset never starts a duplicate over live handles.
        """
        if self._watcher is None or self.started or not self.can_retry:
            return self.started
        try:
            await self._watcher.start()
        except asyncio.CancelledError:
            await self._stop_failed_start()
            raise
        except Exception:
            logger.warning(
                "Failed to start the file watcher after embedding recovery — "
                "file edits are not auto-indexed until the next reset or restart",
                exc_info=True,
            )
            # ``start`` publishes the observer and the processor task before it
            # can fail, so whatever this attempt left running is stopped here
            # or never.
            await self._stop_failed_start()
            return False
        self.started = True
        return True

    async def _stop_failed_start(self) -> None:
        """Stop what a failed ``start`` left running; bar the retry if it can't."""
        if self._watcher is None:
            return
        try:
            await self._watcher.stop()
        except asyncio.CancelledError:
            self.can_retry = False
            logger.warning("Recovery cleanup of the file watcher was cancelled")
            raise
        except Exception:
            self.can_retry = False
            logger.warning(
                "Recovery cleanup of the file watcher failed — no further in-process "
                "retry will start over it; restart the server to recover auto-indexing",
                exc_info=True,
            )
