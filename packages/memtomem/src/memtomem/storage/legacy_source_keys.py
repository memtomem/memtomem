"""Move sources stored under a key from before Unicode folding to the folded key (#2926).

Where keys fold Unicode forms (macOS, :func:`sqlite_helpers.fold_path_form`),
every writer stores the folded key, and a re-index looks a file up by it. Rows
written before folding keep the spelling they were written under: an NFD name,
or a path whose components mix forms. A re-index does not find them, so a
changed file was written again under the folded key while the old rows stayed
searchable, and a hold placed under the old spelling was never released,
because every release names the folded key (#2907).

Opening the store moves such a source to the folded key. Only rows, holds,
pending checks, receipts and cached summaries change their key: chunk ids,
namespaces, scopes and links stay as they are, so the source is the same
source under another spelling of its path.

A source moves only when nothing else answers to the folded key. A source
already split across both spellings, or stored under two legacy spellings, is
left as it is: which set of rows is current cannot be read from the store, and
moving one set next to the other would merge them. Those are counted in a
warning, without their paths.

A policy summary (``<key>`` + :data:`CONSOLIDATED_SUFFIX`) is hidden through
its parent's hold, whether or not the parent has chunks. A key and every key
that adds the suffix to it therefore move together or not at all. That
grouping is a prediction of what the visibility SQL compares, so it is not
trusted on its own.

The SQL draws one more parent relation: it cuts the suffix's length off a
policy-origin key whether or not the key ends in the suffix, and an import can
write such a row. A key and the key that cut names are linked, and a move keeps
that link only if both ends move and the cut of the folded child is the folded
parent, which folding can change. Rather than check either and move both
families together, a family holding either end of such a link stays where it
is. The parent is cut by
SQLite (:func:`sqlite_visibility.policy_parent_sql`), not in Python: the two
differ on a key with an embedded NUL, where SQLite's ``length()`` stops.

Last, each family moves inside a savepoint, and the move is kept only if the
chunks that ranked search and reads by id would hide are the same rows
afterwards. That sees the state at the move and nothing after it: a row with a
hold of its own is hidden before and after a move that separates it from its
parent's hold, until its own hold is released. It is the backstop for a link
the rules above did not name, not the rule for the links they did.

Even on a platform whose native volumes fold Unicode forms (macOS), a mounted
volume that keeps forms apart (NFS, FUSE ext4) can hold an NFD file that is
missing at its NFC spelling or distinct from the NFC file there (#3924). Moving
its key would attach those rows to another file or make the NFD file look
missing. Before moving a family, ``os.lstat`` checks from a daemon thread (with
a bounded wait and stalled-thread cap, so a stalled mount cannot block startup
or process exit) that either the legacy root does not exist on disk or it
names the same ``(st_dev, st_ino)`` entry as its folded spelling.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import queue
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from memtomem.errors import RetryableError, StorageError
from memtomem.models import CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY
from memtomem.storage import sqlite_helpers
from memtomem.storage.sqlite_source_holds_ops import SourceHoldOps
from memtomem.storage.sqlite_visibility import (
    NOT_WITHHELD_CHUNKS,
    VISIBLE_SOURCE_CHUNKS,
    policy_parent_sql,
)

logger = logging.getLogger(__name__)

# Tables that key one source's state by its path string, beside ``chunks``.
_KEYED_TABLES = ("held_sources", "pending_source_checks", "source_index_receipts")

# ``_memtomem_meta`` key prefixes of a source's cached summaries
# (``SqliteBackend._move_ai_summary_cache`` moves the same two).
_CACHE_PREFIXES = ("ai_summary:", "chunk_descriptions:ai_summary:")

# The predicates the reads use, unchanged, so a move is judged by what they
# would see. Ranked search applies both; a read by id applies only the second.
# They are compared one by one: a row both hide can lose only the second, and
# a combined set would not notice that the read by id now returns it. Both
# fragments are module constants of ``sqlite_visibility``; nothing from input.
_HIDDEN_FROM_SEARCH = f"SELECT rowid FROM chunks WHERE NOT ({VISIBLE_SOURCE_CHUNKS})"  # nosec B608
_WITHHELD_BY_ID = f"SELECT rowid FROM chunks WHERE NOT ({NOT_WITHHELD_CHUNKS})"  # nosec B608

_Hidden = tuple[frozenset[int], frozenset[int]]

# How long startup waits on one legacy/folded ``os.lstat`` pair before treating
# the mount as stalled and leaving that family for a later open (#3924).
_PROBE_TIMEOUT_S = 2.0
# Bound daemon threads left behind by stalled mounts across opens in one process.
_MAX_STALLED_PROBES = 8

_stalled_probes_lock = threading.Lock()
_stalled_probes: set[threading.Thread] = set()
_PREPROBED_PAIRS: contextvars.ContextVar[dict[tuple[str, str], bool] | None] = (
    contextvars.ContextVar("memtomem_legacy_key_probes", default=None)
)


@dataclass(frozen=True)
class RekeyResult:
    moved: int
    left: int


def _lstat_identity(path: str) -> tuple[str, tuple[int, int] | None]:
    """Return ``("missing", None)``, ``("error", None)``, or ``("present", dev_ino)``."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return ("missing", None)
    except OSError:
        return ("error", None)
    if info.st_ino == 0:
        return ("present", None)
    return ("present", (info.st_dev, info.st_ino))


def _same_file_or_absent_legacy(legacy: str, folded: str) -> bool:
    """Whether ``legacy`` may move to ``folded`` according to on-disk ``lstat`` (#3924).

    When ``legacy`` does not exist on disk there is no live unfolded file to
    mis-key (deleted sources, or form-preserving test trees where only the
    folded path was created). When ``legacy`` exists, ``folded`` must exist
    too and share its ``(st_dev, st_ino)`` identity; zero inodes and non-missing
    ``OSError`` failures fail closed.
    """
    legacy_state, legacy_id = _lstat_identity(legacy)
    if legacy_state == "missing":
        return True
    if legacy_state != "present" or legacy_id is None:
        return False
    folded_state, folded_id = _lstat_identity(folded)
    return folded_state == "present" and folded_id is not None and folded_id == legacy_id


def _prune_stalled_probes_locked() -> None:
    dead = [thread for thread in _stalled_probes if not thread.is_alive()]
    for thread in dead:
        _stalled_probes.discard(thread)


def _stalled_budget_exhausted() -> bool:
    with _stalled_probes_lock:
        _prune_stalled_probes_locked()
        return len(_stalled_probes) >= _MAX_STALLED_PROBES


def _record_stalled_probe(thread: threading.Thread) -> None:
    with _stalled_probes_lock:
        _prune_stalled_probes_locked()
        _stalled_probes.add(thread)


def _start_probe_batch(
    batch: Sequence[tuple[str, str]],
    emit: Callable[[tuple[int, bool]], None],
) -> threading.Thread | None:
    """Run ``_same_file_or_absent_legacy`` over *batch* on a daemon thread."""

    def run() -> None:
        for offset, (legacy, folded) in enumerate(batch):
            try:
                same = _same_file_or_absent_legacy(legacy, folded)
            except Exception:
                logger.warning("Legacy source-key probe failed for %s", legacy, exc_info=True)
                same = False
            emit((offset, same))

    thread = threading.Thread(
        target=contextvars.copy_context().run,
        args=(run,),
        name="memtomem-legacy-key-probe",
        daemon=True,
    )
    try:
        thread.start()
    except RuntimeError as exc:
        logger.warning("Could not start legacy source-key probe: %s", exc)
        return None
    return thread


def _probe_pairs_sync(pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], bool]:
    """Probe ``(legacy, folded)`` pairs on daemon threads with bounded waits."""
    results: dict[tuple[str, str], bool] = {}
    idx = 0
    while idx < len(pairs):
        if _stalled_budget_exhausted():
            logger.warning(
                "Legacy source-key probes stalled; skipping remaining %d check(s)",
                len(pairs) - idx,
            )
            for pair in pairs[idx:]:
                results[pair] = False
            break
        batch = pairs[idx:]
        q: queue.SimpleQueue[tuple[int, bool]] = queue.SimpleQueue()
        thread = _start_probe_batch(batch, q.put)
        if thread is None:
            for pair in batch:
                results[pair] = False
            break
        next_offset = 0
        stalled = False
        while next_offset < len(batch):
            try:
                offset, same = q.get(timeout=_PROBE_TIMEOUT_S)
            except queue.Empty:
                stalled_pair = batch[next_offset]
                logger.warning("Legacy source-key probe timed out: %s", stalled_pair[0])
                results[stalled_pair] = False
                _record_stalled_probe(thread)
                idx += next_offset + 1
                stalled = True
                break
            results[batch[offset]] = same
            next_offset += 1
        if not stalled:
            thread.join(timeout=0.1)
            break
    return results


def _safe_put_threadsafe(
    loop: asyncio.AbstractEventLoop,
    aq: asyncio.Queue[tuple[int, bool]],
    item: tuple[int, bool],
) -> None:
    try:
        loop.call_soon_threadsafe(aq.put_nowait, item)
    except RuntimeError:
        pass  # The loop that asked has closed.


async def _probe_pairs_async(pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], bool]:
    """Non-blocking counterpart of :func:`_probe_pairs_sync` for async store open."""
    results: dict[tuple[str, str], bool] = {}
    loop = asyncio.get_running_loop()
    idx = 0
    while idx < len(pairs):
        if _stalled_budget_exhausted():
            logger.warning(
                "Legacy source-key probes stalled; skipping remaining %d check(s)",
                len(pairs) - idx,
            )
            for pair in pairs[idx:]:
                results[pair] = False
            break
        batch = pairs[idx:]
        aq: asyncio.Queue[tuple[int, bool]] = asyncio.Queue()

        def emit(item: tuple[int, bool], *, q: asyncio.Queue[tuple[int, bool]] = aq) -> None:
            _safe_put_threadsafe(loop, q, item)

        thread = _start_probe_batch(batch, emit)
        if thread is None:
            for pair in batch:
                results[pair] = False
            break
        next_offset = 0
        stalled = False
        while next_offset < len(batch):
            try:
                offset, same = await asyncio.wait_for(aq.get(), timeout=_PROBE_TIMEOUT_S)
            except TimeoutError:
                stalled_pair = batch[next_offset]
                logger.warning("Legacy source-key probe timed out: %s", stalled_pair[0])
                results[stalled_pair] = False
                _record_stalled_probe(thread)
                idx += next_offset + 1
                stalled = True
                break
            except asyncio.CancelledError:
                if thread.is_alive():
                    _record_stalled_probe(thread)
                raise
            results[batch[offset]] = same
            next_offset += 1
        if not stalled:
            break
    return results


def _root(key: str) -> str:
    """``key`` without every trailing :data:`CONSOLIDATED_SUFFIX`.

    A key ending in the suffix is a policy summary whose visibility follows the
    key without it, and that key can itself be a summary, so the whole chain
    shares one root and moves as one family.
    """
    while key.endswith(CONSOLIDATED_SUFFIX):
        key = key[: -len(CONSOLIDATED_SUFFIX)]
    return key


def _lock_contended(exc: sqlite3.OperationalError) -> bool:
    primary = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    return primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _legacy_chunk_keys(db: sqlite3.Connection) -> list[str]:
    fold = sqlite_helpers.fold_path_form
    return [
        row[0]
        for row in db.execute("SELECT DISTINCT source_file FROM chunks")
        if fold(row[0]) != row[0]
    ]


def _keys_with_state(db: sqlite3.Connection) -> set[str]:
    """Every source key the store holds anything under."""
    keys = {row[0] for row in db.execute("SELECT DISTINCT source_file FROM chunks")}
    for table in _KEYED_TABLES:
        keys.update(row[0] for row in db.execute(f"SELECT source_file FROM {table}"))  # nosec B608
    for prefix in _CACHE_PREFIXES:
        rows = db.execute(
            "SELECT key FROM _memtomem_meta WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        )
        keys.update(row[0][len(prefix) :] for row in rows)
    return keys


def _policy_links(db: sqlite3.Connection) -> sqlite3.Cursor:
    """The exact child and parent spellings used by the visibility SQL."""
    # The origin is a literal, as in ``idx_chunks_policy_source``'s predicate:
    # SQLite uses a partial index for a literal that matches it, and whether it
    # does for a bound parameter depends on its version. Both fragments are
    # module constants; nothing from input.
    return db.execute(
        f"SELECT DISTINCT source_file, {policy_parent_sql('source_file')} "  # nosec B608
        f"FROM chunks WHERE origin = '{ORIGIN_CONSOLIDATION_POLICY}'"
    )


def _cut_linked_keys(db: sqlite3.Connection, keys: set[str]) -> set[str]:
    """Both ends of every link the visibility SQL draws beyond a summary's suffix.

    For each policy-origin key, the parent is what the SQL cuts off it. When the
    store holds something under that parent (``''`` included), the two are
    linked, unless the key is exactly the parent plus the suffix: that link is
    the one :func:`_root` already keeps inside one family.
    """
    linked: set[str] = set()
    for key, parent in _policy_links(db):
        if parent in keys and key != parent + CONSOLIDATED_SUFFIX:
            linked.update((key, parent))
    return linked


def _hidden(db: sqlite3.Connection) -> _Hidden:
    return (
        frozenset(row[0] for row in db.execute(_HIDDEN_FROM_SEARCH)),
        frozenset(row[0] for row in db.execute(_WITHHELD_BY_ID)),
    )


def _moves_keep_hidden(db: sqlite3.Connection, families: list[list[str]], hidden: _Hidden) -> bool:
    """Move ``families``, and keep the moves only if the same rows stay hidden."""
    db.execute("SAVEPOINT legacy_source_keys")
    try:
        for family in families:
            for key in family:
                _move(db, key, sqlite_helpers.fold_path_form(key))
        kept = _hidden(db) == hidden
        if not kept:
            db.execute("ROLLBACK TO legacy_source_keys")
    finally:
        db.execute("RELEASE legacy_source_keys")
    return kept


def _moves_that_keep_hidden(
    db: sqlite3.Connection, families: list[list[str]], hidden: _Hidden
) -> list[list[str]]:
    """Move as many of ``families`` as change nothing hidden; return those moved.

    A batch that changes something is halved and each half tried against the
    same snapshot, so one family that must stay costs about two reads per
    halving instead of one per family. Moves kept earlier changed nothing, so
    the snapshot still describes the store when the next half is tried.
    """
    if not families or _moves_keep_hidden(db, families, hidden):
        return families
    if len(families) == 1:
        return []
    half = len(families) // 2
    return _moves_that_keep_hidden(db, families[:half], hidden) + _moves_that_keep_hidden(
        db, families[half:], hidden
    )


def _move(db: sqlite3.Connection, old: str, new: str) -> None:
    """Re-key everything stored under ``old`` to ``new``, which holds nothing."""
    changed = 0
    # FTS first, while the rows still carry ``old``.
    db.execute(
        "UPDATE chunks_fts SET source_file=? "
        "WHERE rowid IN (SELECT rowid FROM chunks WHERE source_file=?)",
        (sqlite_helpers.fts_source_text(new), old),
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(chunks)").fetchall()}
    changed += db.execute(
        "UPDATE chunks SET source_file=? WHERE source_file=?", (new, old)
    ).rowcount
    if "source_stem_cf" in cols:
        db.execute(
            "UPDATE chunks SET source_stem_cf=? WHERE source_file=?",
            (sqlite_helpers.cited_source_stem_key(new), new),
        )
    for table in _KEYED_TABLES:
        changed += db.execute(
            f"UPDATE {table} SET source_file=? WHERE source_file=?",  # nosec B608
            (new, old),
        ).rowcount
    for prefix in _CACHE_PREFIXES:
        changed += db.execute(
            "UPDATE _memtomem_meta SET key=? WHERE key=?", (prefix + new, prefix + old)
        ).rowcount
    if changed:
        # Both keys advance: a release prepared against either spelling before
        # the move cannot lift a hold placed after it. The old key's row is
        # kept, so its generation never repeats.
        SourceHoldOps._bump_source_visibility(db, old)
        SourceHoldOps._bump_source_visibility(db, new)


def _movable_candidates(db: sqlite3.Connection) -> tuple[list[list[str]], int]:
    """Return ``(movable_families, skipped_count)`` for sources with legacy keys."""
    fold = sqlite_helpers.fold_path_form
    with_state = _keys_with_state(db)
    linked = _cut_linked_keys(db, with_state)
    families: defaultdict[str, set[str]] = defaultdict(set)
    for key in with_state:
        families[fold(_root(key))].add(key)
    candidates = [
        sorted(families[folded_root])
        for folded_root in sorted({fold(_root(key)) for key in _legacy_chunk_keys(db)})
    ]
    movable = [
        family
        for family in candidates
        if len({_root(k) for k in family}) == 1 and linked.isdisjoint(family)
    ]
    return movable, len(candidates) - len(movable)


def _probe_targets(movable: Sequence[list[str]]) -> list[tuple[str, str]]:
    fold = sqlite_helpers.fold_path_form
    return sorted({(r := _root(family[0]), fold(r)) for family in movable})


async def probe_legacy_source_keys(db: sqlite3.Connection) -> dict[tuple[str, str], bool] | None:
    """Pre-probe legacy root pairs off the event loop before :func:`rekey_legacy_source_keys`."""
    if not sqlite_helpers.FOLDS_UNICODE_FORMS or not _legacy_chunk_keys(db):
        return None
    movable, _ = _movable_candidates(db)
    pairs = _probe_targets(movable)
    if not pairs:
        return {}
    return await _probe_pairs_async(pairs)


@contextlib.contextmanager
def use_preprobed_legacy_keys(
    probed: dict[tuple[str, str], bool] | None,
) -> Iterator[None]:
    """Bind *probed* for a following synchronous :func:`rekey_legacy_source_keys` call."""
    token = _PREPROBED_PAIRS.set(probed)
    try:
        yield
    finally:
        _PREPROBED_PAIRS.reset(token)


def rekey_legacy_source_keys(db: sqlite3.Connection) -> RekeyResult:
    """Move each source stored only under a legacy spelling to its folded key.

    Runs on the writer connection when the store opens, with no transaction of
    its own open. Does nothing where keys do not fold. The scan before the lock
    only decides whether there is work and probes disk identity outside the
    SQLite write lock; with work, everything is read again under
    ``BEGIN IMMEDIATE`` and the moves commit together or not at all.
    """
    if not sqlite_helpers.FOLDS_UNICODE_FORMS or not _legacy_chunk_keys(db):
        return RekeyResult(0, 0)
    fold = sqlite_helpers.fold_path_form
    probed = _PREPROBED_PAIRS.get()
    if probed is None:
        pre_movable, _ = _movable_candidates(db)
        pairs = _probe_targets(pre_movable)
        probed = _probe_pairs_sync(pairs) if pairs else {}
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        # Only another writer is a reason to start without moving; any other
        # failure (I/O, a corrupt file) is the store failing to open.
        if not _lock_contended(exc):
            raise
        logger.warning(
            "Did not move sources stored under a legacy key to the folded key: %s; "
            "the next start tries again",
            exc,
        )
        return RekeyResult(0, 0)
    try:
        # One family per folded root: every key with state whose root folds
        # alike, whatever its spelling. It moves only when all of them share
        # one legacy root spelling, so nothing answers to the folded spelling
        # yet and every summary keeps the parent it is judged by. A family
        # holding either end of a cut link (:func:`_cut_linked_keys`) stays,
        # and a family whose legacy root exists on disk must match its folded
        # spelling by ``lstat`` (#3924).
        movable, left = _movable_candidates(db)
        verified = [
            family for family in movable if probed.get((r := _root(family[0]), fold(r)), False)
        ]
        left += len(movable) - len(verified)
        if verified:
            kept = _moves_that_keep_hidden(db, verified, _hidden(db))
            left += len(verified) - len(kept)
            verified = kept
        moved = len(verified)
        db.execute("COMMIT")
    except BaseException:
        db.rollback()
        raise
    if moved:
        logger.info("Moved %d source(s) from a legacy key to the folded key", moved)
    if left:
        logger.warning(
            "%d source(s) stored under a legacy key, from before Unicode folding, were left "
            "as they are: another spelling of the same path also holds rows or state, the "
            "legacy path and its folded spelling are not confirmed to be the same file on "
            "disk, a policy summary's key is linked to another key beyond the suffix, or "
            "moving them would change which chunks are hidden (#2926, #3924)",
            left,
        )
    return RekeyResult(moved, left)


@dataclass(frozen=True)
class StoredSpelling:
    generation: int
    # Recheck identity and ownership at commit: an import can write without
    # taking the file lock or changing the visibility generation.
    rows: tuple[tuple[str, str, str, str, str | None, str, str, int | None, int | None, str], ...]


class SourceKeyLookup:
    """Avoid a DISTINCT scan per file when checking case and Unicode variants.

    Other connections invalidate the lookup through data_version. For local
    writes keep candidate spellings only. A rollback or delete can leave a
    false positive, so verify candidates against the source index on use.
    """

    def __init__(self, db: sqlite3.Connection | None = None) -> None:
        self._version: int | None = None
        self._keys: defaultdict[str, set[str]] = defaultdict(set)
        if db is None:  # One-shot lookup on a leased, query-only connection.
            return
        db.create_function("remember_source_key", 1, self._remember)
        db.execute(
            "CREATE TEMP TRIGGER remember_insert AFTER INSERT ON main.chunks "
            "BEGIN SELECT remember_source_key(NEW.source_file); END"
        )
        db.execute(
            "CREATE TEMP TRIGGER remember_update AFTER UPDATE OF source_file ON main.chunks "
            "BEGIN SELECT remember_source_key(NEW.source_file); END"
        )

    def _remember(self, key: str) -> None:
        self._keys[sqlite_helpers._caseless(key)].add(key)
        self._keys[sqlite_helpers._uppercased(key)].add(key)

    def _refresh(self, db: sqlite3.Connection, *, committed: bool = False) -> None:
        version = db.execute("PRAGMA data_version").fetchone()[0]
        if self._version != version:
            self._keys.clear()
            for (key,) in db.execute("SELECT DISTINCT source_file FROM chunks"):
                self._remember(key)
            # A scan inside a transaction may omit a key that rollback
            # restores. data_version does not change on a local rollback.
            self._version = version if committed or not db.in_transaction else None

    def _candidates(self, db: sqlite3.Connection, source: str) -> list[str]:
        candidates = self._keys.get(sqlite_helpers._caseless(source), set()) | self._keys.get(
            sqlite_helpers._uppercased(source), set()
        )
        candidates.discard(source)
        return [
            key
            for key in sorted(candidates)
            if db.execute("SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (key,)).fetchone()
        ]

    def legacy_keys(
        self, db: sqlite3.Connection, source: str, *, committed: bool = False
    ) -> list[str]:
        """Only Unicode normalization, never case or a shared inode, authorizes a move."""
        if not sqlite_helpers.FOLDS_UNICODE_FORMS:
            return []
        self._refresh(db, committed=committed)
        return [
            key
            for key in self._candidates(db, source)
            if sqlite_helpers.fold_path_form(key) == source
            and _same_file_or_absent_legacy(key, source)
        ]

    def snapshot(self, db: sqlite3.Connection, source: str) -> dict[str, StoredSpelling]:
        if not sqlite_helpers.FOLDS_UNICODE_FORMS:
            return {}
        # Keep discovery, visibility generations and chunk metadata on one
        # SQLite snapshot. A commit-time check borrows the write transaction.
        committed = not db.in_transaction
        with sqlite_helpers.read_snapshot(db):
            aliases = self.legacy_keys(db, source, committed=committed)
            # A missing legacy path alone does not prove that the live file
            # can be identified at commit. Leave those rows alone on mounts
            # without inodes. Scope checks still consult key_spellings.
            if aliases and _lstat_identity(source)[1] is None:
                return {}
            return _snapshot(db, source, aliases)

    def reject_twins(self, db: sqlite3.Connection, sources: set[str]) -> None:
        """Check a whole import against the same view, including its own inserts."""
        self._refresh(db)
        for source in sources:
            candidates = self._candidates(db, source)
            if sqlite_helpers.source_twins(source, candidates) or any(
                sqlite_helpers.fold_path_form(key) == source
                and _same_file_or_absent_legacy(key, source)
                for key in candidates
            ):
                raise StorageError("Bundle would store another spelling of the same file.")


def _snapshot(db: sqlite3.Connection, source: str, aliases: list[str]) -> dict[str, StoredSpelling]:
    if not aliases:
        return {}
    generations = {}
    for key in [source, *aliases]:
        row = db.execute(
            "SELECT generation FROM source_visibility_generations WHERE source_file=?", (key,)
        ).fetchone()
        rows = db.execute(
            "SELECT id, content_hash, namespace, scope, project_root, heading_hierarchy, tags, "
            "valid_from_unix, valid_to_unix, retrieval_context FROM chunks "
            "WHERE source_file=? ORDER BY id",
            (key,),
        )
        generations[key] = StoredSpelling(row[0] if row else 0, tuple(rows))
    return generations


def validate_source_aliases(
    lookup: SourceKeyLookup,
    db: sqlite3.Connection,
    source: str,
    snapshot: dict[str, StoredSpelling],
) -> None:
    """Run only inside the transaction applying the diff over all spellings."""
    if lookup.snapshot(db, source) != snapshot:
        raise RetryableError(
            "Source rows or visibility changed during re-index. Retry the current file."
        )
    if not snapshot:
        return
    # Never detach a policy summary from the hold that hides it. The startup
    # migration can move whole families, but this pass validated only one file.
    if any(k.casefold().endswith(CONSOLIDATED_SUFFIX) for k in snapshot) or any(
        sqlite_helpers.fold_path_form(child) == source
        or sqlite_helpers.fold_path_form(parent) == source
        for child, parent in _policy_links(db)
    ):
        raise ValueError("Cannot reconcile legacy source keys linked to a policy summary")


def clear_rebuilt_source_state(
    db: sqlite3.Connection, source: str, snapshot: dict[str, StoredSpelling]
) -> None:
    """Invalidate old receipts and retire legacy holds within the rebuild transaction."""
    for key in snapshot:
        db.execute("DELETE FROM source_index_receipts WHERE source_file=?", (key,))
        for prefix in _CACHE_PREFIXES:
            db.execute("DELETE FROM _memtomem_meta WHERE key=?", (prefix + key,))
        if key != source:
            if not SourceHoldOps._clear_source_visibility(db, key):
                SourceHoldOps._bump_source_visibility(db, key)


def preserve_rebuilt_chunks(db: sqlite3.Connection, ids: list[str]) -> Callable[[], None]:
    """Save state for matched IDs before their DELETE cascades, under the writer lock.

    Stale IDs have already been deleted normally. The caller reinserts the
    matched IDs with their final positions before calling restore. Rebuild
    FTS and vectors normally, but retain entities from earlier scans.
    """
    args = (json.dumps(ids),)
    personal = db.execute(
        "SELECT created_at,access_count,use_count,last_accessed_at,importance_score,id "
        "FROM chunks WHERE id IN (SELECT value FROM json_each(?))",
        args,
    ).fetchall()
    history = db.execute(
        "SELECT id,chunk_id,action,query_hash,created_at FROM access_log "
        "WHERE chunk_id IN (SELECT value FROM json_each(?))",
        args,
    ).fetchall()
    entities = db.execute(
        "SELECT id,chunk_id,entity_type,entity_value,confidence,position,created_at "
        "FROM chunk_entities WHERE chunk_id IN (SELECT value FROM json_each(?))",
        args,
    ).fetchall()
    relations = db.execute(
        "SELECT source_id,target_id,relation_type,created_at FROM chunk_relations "
        "WHERE source_id IN (SELECT value FROM json_each(?1)) "
        "OR target_id IN (SELECT value FROM json_each(?1))",
        args,
    ).fetchall()
    links = db.execute(
        "SELECT source_id,target_id,link_type,namespace_target,created_at FROM chunk_links "
        "WHERE source_id IN (SELECT value FROM json_each(?1)) "
        "OR target_id IN (SELECT value FROM json_each(?1))",
        args,
    ).fetchall()
    assertions = db.execute(
        "SELECT source_chunk_id,id FROM memory_assertions "
        "WHERE source_chunk_id IN (SELECT value FROM json_each(?))",
        args,
    ).fetchall()

    def restore() -> None:
        db.executemany(
            "UPDATE chunks SET created_at=?,access_count=?,use_count=?,last_accessed_at=?,"
            "importance_score=? WHERE id=?",
            personal,
        )
        db.executemany(
            "INSERT INTO access_log(id,chunk_id,action,query_hash,created_at) VALUES (?,?,?,?,?)",
            history,
        )
        db.executemany(
            "INSERT INTO chunk_entities(id,chunk_id,entity_type,entity_value,confidence,position,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            entities,
        )
        db.executemany(
            "INSERT INTO chunk_relations(source_id,target_id,relation_type,created_at) VALUES (?,?,?,?)",
            relations,
        )
        # A deleted target cascades. A deleted source leaves a NULL endpoint.
        db.executemany(
            "INSERT INTO chunk_links(source_id,target_id,link_type,namespace_target,created_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(target_id,link_type) DO UPDATE SET source_id=excluded.source_id",
            links,
        )
        db.executemany("UPDATE memory_assertions SET source_chunk_id=? WHERE id=?", assertions)

    return restore
