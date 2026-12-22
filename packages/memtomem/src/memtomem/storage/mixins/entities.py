"""Entity storage mixin — CRUD for chunk_entities table."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem.errors import StorageError
from memtomem.storage.sqlite_helpers import escape_like, namespace_sql
from memtomem.storage.sqlite_scope import scope_context_sql, scope_sort_priority_case
from memtomem.storage.sqlite_visibility import VISIBLE_SOURCE_C

if TYPE_CHECKING:
    from memtomem.models import Chunk, NamespaceFilter, ScopeFilter

# ``_memtomem_meta`` key for the one-time entity backfill (#2133). Values:
# a decimal ``chunks.rowid`` cursor while the walk is in progress, ``done``
# once every pre-existing chunk has had an extraction attempt, or ``stale``
# when content was written while ``indexing.extract_entities`` was off *after*
# ``done`` — a machine-readable record that coverage has a gap the write path
# was told not to fill. The backfill itself never re-runs on ``stale`` (the
# gap is the user's explicit opt-out; the documented remediation is
# ``mem_entity_scan``); consumers that need full coverage gate on ``done``.
_ENTITY_BACKFILL_KEY = "entity_backfill_v1"
ENTITY_BACKFILL_DONE = "done"
ENTITY_BACKFILL_STALE = "stale"


_INSERT_ENTITIES_SQL = (
    "INSERT INTO chunk_entities (chunk_id, entity_type, entity_value, "
    "confidence, position, created_at) VALUES (?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(chunk_id, entity_type, entity_value COLLATE NOCASE) DO NOTHING"
)


class EntityMixin:
    """Mixin providing entity extraction storage methods.

    Requires ``self._get_db()`` and ``self._in_transaction`` from the backend:
    the write methods gate their commit/rollback on ``_in_transaction`` so they
    compose under the backend's ``transaction()`` context manager.
    """

    def _entity_write_error(self, op_name: str, exc: Exception) -> StorageError:
        """Build a StorageError whose rollback claim matches transaction ownership."""
        if self._in_transaction:
            return StorageError(f"{op_name} failed: {exc}")
        return StorageError(f"{op_name} failed, transaction rolled back: {exc}")

    async def _replace_entities_batch(
        self, chunk_entities: Sequence[tuple[str, list[dict]]], *, op_name: str
    ) -> int:
        if not chunk_entities:
            return 0
        db = self._get_db()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        # Build params before touching the DB: a malformed entity dict (missing a
        # required key) must raise BEFORE the DELETE, never mid-transaction (#1572).
        # Collapse repeated chunk_ids with last-entry-wins so a later ``(cid, [])``
        # clears prior entries for ``cid`` instead of merging them (#4252).
        latest_by_chunk = dict(chunk_entities)
        chunk_ids: list[str] = list(latest_by_chunk.keys())
        rows: list[tuple[str, str, str, float, int, str]] = []
        for chunk_id, entities in latest_by_chunk.items():
            for e in entities:
                rows.append(
                    (
                        chunk_id,
                        e["entity_type"],
                        e["entity_value"],
                        e.get("confidence", 1.0),
                        e.get("position", 0),
                        now,
                    )
                )

        try:
            # The rollback itself lives in the context manager (#2167), which
            # also covers a ``BaseException`` this handler would miss; the
            # ``except`` below stays for the ``StorageError`` translation that
            # callers of this method match on.
            with self._rolls_back_if_standalone(db):
                batch_size = 500
                for i in range(0, len(chunk_ids), batch_size):
                    batch = chunk_ids[i : i + batch_size]
                    marks = ",".join("?" * len(batch))
                    db.execute(f"DELETE FROM chunk_entities WHERE chunk_id IN ({marks})", batch)
                inserted = 0
                if rows:
                    # Targeted conflict clause, not ``INSERT OR IGNORE`` (#2145): two
                    # rows differing only in the case of ``entity_value`` are one
                    # mention as far as ``idx_entities_unique`` — and the Stage-7b
                    # boost, which matches ``COLLATE NOCASE`` — are concerned, so the
                    # second is dropped rather than raising mid-transaction. Naming the
                    # conflict target keeps *only* that collision silent: ``OR IGNORE``
                    # would swallow a ``NOT NULL`` violation too, and since the DELETE
                    # above has already run, a malformed row would then leave the chunk
                    # with fewer entities than it had and no error to say so.
                    cur = db.executemany(_INSERT_ENTITIES_SQL, rows)
                    inserted = cur.rowcount
                self._commit_if_standalone(db)
        except Exception as exc:
            raise self._entity_write_error(op_name, exc) from exc
        # Rows actually stored, not rows offered: a caller counting entities
        # would otherwise over-report the ones the conflict clause collapsed.
        return inserted

    async def upsert_entities(self, chunk_id: str, entities: list[dict]) -> int:
        """Insert entities for a chunk. Replaces existing entities if any."""
        if not entities:
            return 0
        return await self._replace_entities_batch([(chunk_id, entities)], op_name="upsert_entities")

    async def replace_entities_batch(self, chunk_entities: Sequence[tuple[str, list[dict]]]) -> int:
        """Atomically replace entities for multiple chunks in one transaction (#3112).

        Unlike :meth:`upsert_entities`, an empty list for a ``chunk_id``
        deletes any existing entities for that chunk, matching
        :func:`~memtomem.tools.entity_sync.sync_entities_for_chunks`.
        Repeated ``chunk_id`` entries use last-entry-wins semantics.
        """
        return await self._replace_entities_batch(chunk_entities, op_name="replace_entities_batch")

    async def filter_persisted_chunk_ids(self, chunk_ids: list[str]) -> set[str]:
        """Return which of ``chunk_ids`` actually have a ``chunks`` row.

        ``chunk_entities`` is a child of ``chunks`` under an enforced foreign
        key, so a writer that extracts entities alongside a chunk write has to
        know which of the chunks it handed over were really stored. Not all of
        them necessarily were: ``upsert_chunks`` inserts ``OR IGNORE`` against
        the #691 uniqueness index, so when two processes index the same file
        concurrently the loser's freshly-generated id is dropped on the floor —
        its content lives on under the winner's id, and the winner's own pass
        writes the entities for it. Inserting for the dropped id would raise
        ``FOREIGN KEY constraint failed`` and roll back the whole write.

        Reads through the writer connection deliberately: the caller is
        typically *inside* the chunk-write transaction, and the read pool's
        separate connections cannot see rows that transaction has not committed
        yet — from there every id would look absent.
        """
        if not chunk_ids:
            return set()
        db = self._get_db()
        found: set[str] = set()
        # Chunked to stay under SQLite's 999-host-parameter limit on older
        # builds, matching the batching in the schema migrations.
        batch_size = 500
        for i in range(0, len(chunk_ids), batch_size):
            batch = chunk_ids[i : i + batch_size]
            marks = ",".join("?" * len(batch))
            found.update(
                row[0]
                for row in db.execute(
                    f"SELECT id FROM chunks WHERE id IN ({marks})", batch
                ).fetchall()
            )
        return found

    async def delete_entities_for_chunk(self, chunk_id: str) -> int:
        db = self._get_db()
        try:
            # Rollback in the context manager (#2167); the ``except`` is the
            # ``StorageError`` translation callers match on.
            with self._rolls_back_if_standalone(db):
                cur = db.execute("DELETE FROM chunk_entities WHERE chunk_id = ?", (chunk_id,))
                self._commit_if_standalone(db)
        except Exception as exc:
            raise self._entity_write_error("delete_entities_for_chunk", exc) from exc
        return cur.rowcount

    async def list_chunks_missing_entities(
        self, *, after_rowid: int = 0, limit: int = 500
    ) -> list[tuple[int, Chunk]]:
        """One page of chunks that have no ``chunk_entities`` rows at all.

        The one-time backfill's read primitive (#2133). Keyed on ``rowid``
        rather than OFFSET so the walk stays stable while the backfill's own
        writes shrink the "missing" set between pages — an OFFSET would slide
        over rows as earlier ones gain entities. "Missing" is row-presence,
        deliberately: there is no per-chunk "extraction attempted" marker, so a
        chunk whose content yields no entities is indistinguishable here from
        one never visited. The caller's completion flag, not this predicate, is
        what stops entity-less chunks being re-walked forever.

        Reads the committed state through the read pool; the backfill re-checks
        each page on the writer connection inside its transaction before
        writing (``filter_unextracted_chunk_ids``).
        """
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT chunks.rowid, chunks.* FROM chunks "
                "WHERE chunks.rowid > ? AND NOT EXISTS "
                "(SELECT 1 FROM chunk_entities e WHERE e.chunk_id = chunks.id) "
                "ORDER BY chunks.rowid LIMIT ?",
                (after_rowid, limit),
            ).fetchall()
        return [(row[0], self._row_to_chunk(row[1:])) for row in rows]

    async def filter_unextracted_chunk_ids(self, chunk_ids: list[str]) -> set[str]:
        """Return which of ``chunk_ids`` still have zero ``chunk_entities`` rows.

        The backfill's in-transaction re-check. Selection happens on the read
        pool before the write lock is taken, so a concurrent ``mem_entity_scan``
        (possibly an LLM pass, strictly richer than the regex extractor) can
        populate a selected chunk in between — and ``upsert_entities`` deletes
        before inserting, so writing that chunk anyway would replace the richer
        rows. Reading through the writer connection under the transaction sees
        everything committed before the write lock, and nothing else can commit
        while it is held.
        """
        if not chunk_ids:
            return set()
        db = self._get_db()
        extracted: set[str] = set()
        # Chunked under SQLite's 999-host-parameter floor, like
        # ``filter_persisted_chunk_ids`` above.
        batch_size = 500
        for i in range(0, len(chunk_ids), batch_size):
            batch = chunk_ids[i : i + batch_size]
            marks = ",".join("?" * len(batch))
            extracted.update(
                row[0]
                for row in db.execute(
                    f"SELECT DISTINCT chunk_id FROM chunk_entities WHERE chunk_id IN ({marks})",
                    batch,
                ).fetchall()
            )
        return {cid for cid in chunk_ids if cid not in extracted}

    async def entity_backfill_get_state(self) -> str | None:
        """Read the ``entity_backfill_v1`` marker (cursor, ``done``, ``stale``)."""
        async with self._lease_read_db() as db:
            row = db.execute(
                "SELECT value FROM _memtomem_meta WHERE key = ?", (_ENTITY_BACKFILL_KEY,)
            ).fetchone()
        return row[0] if row else None

    async def entity_backfill_set_state(self, value: str) -> None:
        """Write the ``entity_backfill_v1`` marker.

        Direct SQL rather than ``MetaManager.set_meta``: the backend constructs
        its manager with the standalone commit, so a ``set_meta`` inside an
        owned ``transaction()`` would end the owner's transaction and trip the
        #2168 ownership guard. The ``stale`` arming runs inside the indexer's
        chunk-write transaction, so this write has to compose the same way the
        other mixin writers do.
        """
        db = self._get_db()
        try:
            with self._rolls_back_if_standalone(db):
                db.execute(
                    "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
                    (_ENTITY_BACKFILL_KEY, value),
                )
                self._commit_if_standalone(db)
        except Exception as exc:
            raise self._entity_write_error("entity_backfill_set_state", exc) from exc

    async def search_entities(
        self,
        entity_type: str | None = None,
        value: str | None = None,
        namespace_filter: NamespaceFilter | None = None,
        limit: int = 50,
        *,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
    ) -> list[dict]:
        """Search entities, optionally filtered by type, value substring, and namespace.

        ``value`` is a literal substring: ``%`` and ``_`` in it match only
        themselves. ``namespace_filter`` is applied as given — build it with
        :meth:`NamespaceFilter.parse` and the configured system prefixes for a
        default search, since ``None`` here hides nothing.

        The ADR-0011 scope-context fragment is appended unconditionally, the
        same way the search and recall paths append it: this query joins
        ``chunks``, so without it an entity search inside one project returns
        every other project's people, decisions and action items (#2194).
        ``scope_filter`` narrows further, or opts into a deliberate
        cross-project read; ``project_context_root`` is what the default merge
        resolves "this project" against.
        """
        query = (
            "SELECT e.entity_type, e.entity_value, e.confidence, e.chunk_id, "
            "c.content, c.source_file, c.namespace "
            "FROM chunk_entities e "
            "JOIN chunks c ON e.chunk_id = c.id "
            # Fixed internal SQL fragment; all caller values below use binds.
            f"WHERE {VISIBLE_SOURCE_C} "  # nosec B608
        )
        params: list = []

        if entity_type:
            query += "AND e.entity_type = ? "
            params.append(entity_type)
        if value:
            query += "AND e.entity_value LIKE ? ESCAPE '\\' "
            params.append(f"%{escape_like(value)}%")
        if namespace_filter is not None:
            ns_frag, ns_params = namespace_sql(namespace_filter, column_alias="c.")
            if ns_frag:
                query += f"AND ({ns_frag}) "
                params.extend(ns_params)

        scope_frag, scope_params = scope_context_sql(
            scope_filter, project_context_root, column_alias="c."
        )
        query += f"AND ({scope_frag}) "
        params.extend(scope_params)

        # Confidence is the relevance key; equal-confidence rows fall back to
        # the ADR-0011 §3 tier order (``project_local > project_shared >
        # user``) so a restrictive ``limit`` cannot crowd this project's
        # entities out behind user-tier rows. ``e.id`` finishes the sort:
        # rows can tie on every other column here — the uniqueness index
        # separates them by ``entity_type`` — and only the primary key makes
        # the order total, so the same store answers the same query the same
        # way at the ``limit`` boundary.
        query += f"ORDER BY e.confidence DESC, {scope_sort_priority_case('c.')}, e.id LIMIT ?"
        params.append(limit)

        async with self._lease_read_db() as db:
            rows = db.execute(query, params).fetchall()
        return [
            {
                "entity_type": r[0],
                "entity_value": r[1],
                "confidence": r[2],
                "chunk_id": r[3],
                "content_preview": r[4][:120] if r[4] else "",
                "source_file": r[5],
                "namespace": r[6],
            }
            for r in rows
        ]

    async def get_entities_for_chunk(self, chunk_id: str) -> list[dict]:
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT entity_type, entity_value, confidence, position "
                "FROM chunk_entities WHERE chunk_id = ? ORDER BY position",
                (chunk_id,),
            ).fetchall()
        return [
            {"entity_type": r[0], "entity_value": r[1], "confidence": r[2], "position": r[3]}
            for r in rows
        ]

    async def get_extracted_chunk_ids(self, chunk_ids: list[str]) -> set[str]:
        """Return the subset of chunk_ids that already have extracted entities."""
        if not chunk_ids:
            return set()
        from memtomem.storage.sqlite_backend import _param_batches
        from memtomem.storage.sqlite_helpers import placeholders

        # Batched: the entity scan asks about every chunk of a source.
        extracted: set[str] = set()
        async with self._lease_read_db() as db:
            for batch in _param_batches(chunk_ids):
                rows = db.execute(
                    "SELECT DISTINCT chunk_id FROM chunk_entities "
                    f"WHERE chunk_id IN ({placeholders(len(batch))})",
                    batch,
                ).fetchall()
                extracted.update(r[0] for r in rows)
        return extracted

    async def get_matching_entities(
        self,
        chunk_ids: list[str],
        entity_keys: list[tuple[str, str]],
        min_confidence: float = 0.0,
    ) -> dict[str, set[tuple[str, str]]]:
        """Return, per chunk, which of ``entity_keys`` that chunk carries.

        Powers the Stage-7b entity-match boost. Inverted on purpose: only rows
        matching a query entity come back, so the transfer is bounded by
        ``len(entity_keys) * len(chunk_ids)`` tiny tuples rather than every
        entity of every candidate (``decision``/``action_item`` values run to
        200 chars).

        Args:
            chunk_ids: Candidate chunk ids (already namespace/scope-filtered by
                the caller — this query does not re-join ``chunks``).
            entity_keys: ``(entity_type, lowercased value)`` pairs to look for.
            min_confidence: Ignore stored rows below this confidence.

        Returns:
            ``chunk_id`` → set of matched ``(entity_type, lowercased value)``.
            Chunks with no match are absent from the mapping.

        Matching is exact and case-insensitive (``COLLATE NOCASE``, ASCII-only —
        adequate for this entity vocabulary), never substring: a substring match
        would let query entity "git" hit stored "github" and every value
        containing it. ``DISTINCT`` collapses matches across candidate chunks
        into one ``(type, value)`` per query entity, so the caller counts
        distinct keys, never rows. Per-chunk duplicates no longer reach here at
        all — ``idx_entities_unique`` folds them at write time (#2145).
        """
        if not chunk_ids or not entity_keys:
            return {}
        from memtomem.storage.sqlite_helpers import placeholders

        ph = placeholders(len(chunk_ids))
        key_clause = " OR ".join(
            ["(entity_type = ? AND entity_value = ? COLLATE NOCASE)"] * len(entity_keys)
        )
        params: list[object] = [*chunk_ids, min_confidence]
        for entity_type, value in entity_keys:
            params.extend((entity_type, value))

        async with self._lease_read_db() as db:
            rows = db.execute(
                f"SELECT DISTINCT chunk_id, entity_type, lower(entity_value) "
                f"FROM chunk_entities "
                f"WHERE chunk_id IN ({ph}) AND confidence >= ? AND ({key_clause})",
                params,
            ).fetchall()

        matches: dict[str, set[tuple[str, str]]] = {}
        for chunk_id, entity_type, value in rows:
            matches.setdefault(chunk_id, set()).add((entity_type, value))
        return matches

    async def get_entity_type_counts(self) -> dict[str, int]:
        """Return count of entities per type."""
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT entity_type, COUNT(*) FROM chunk_entities GROUP BY entity_type ORDER BY COUNT(*) DESC"
            ).fetchall()
        return {r[0]: r[1] for r in rows}

    # --- Derived entity graph (ADR-0048) -------------------------------------
    #
    # Nothing below writes. A node is ``(entity_type, lower(entity_value))``,
    # an edge is "these two entities are mentioned in the same chunk", and both
    # are computed from ``chunk_entities`` at read time, so the graph cannot
    # disagree with the index it is read from and has nothing to migrate,
    # compact or reset.

    @staticmethod
    def _entity_graph_scope_sql(
        namespace_filter: NamespaceFilter | None,
        scope_filter: ScopeFilter | None,
        project_context_root: Path | None,
        as_of_unix: int | None,
    ) -> tuple[str, list]:
        """WHERE fragment (chunks aliased ``c``) every graph read shares.

        Held sources, the namespace filter, the ADR-0011 scope context and the
        validity window, in that order — the same boundary ``search_entities``
        applies plus the window search applies, so the graph never shows an
        entity a search from the same place could not have returned.
        """
        frag = VISIBLE_SOURCE_C
        params: list = []
        if namespace_filter is not None:
            ns_frag, ns_params = namespace_sql(namespace_filter, column_alias="c.")
            if ns_frag:
                frag += f" AND ({ns_frag})"
                params.extend(ns_params)
        scope_frag, scope_params = scope_context_sql(
            scope_filter, project_context_root, column_alias="c."
        )
        frag += f" AND ({scope_frag})"
        params.extend(scope_params)
        if as_of_unix is not None:
            # Inclusive on both ends, ``NULL`` unbounded: ``chunk_valid_at``.
            frag += (
                " AND (c.valid_from_unix IS NULL OR c.valid_from_unix <= ?)"
                " AND (c.valid_to_unix IS NULL OR c.valid_to_unix >= ?)"
            )
            params.extend((as_of_unix, as_of_unix))
        return frag, params

    async def resolve_entity_nodes(
        self,
        value: str,
        entity_type: str | None = None,
        *,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        as_of_unix: int | None = None,
        min_confidence: float = 0.0,
    ) -> list[dict]:
        """Graph nodes whose value equals ``value`` (case-insensitive, exact).

        One row per entity type the value is stored under, most-mentioned
        first. Exact for the reason ``get_matching_entities`` is: a substring
        would resolve "git" to "github".
        """
        scope_sql, scope_params = self._entity_graph_scope_sql(
            namespace_filter, scope_filter, project_context_root, as_of_unix
        )
        query = (
            "SELECT e.entity_type, MIN(e.entity_value), COUNT(DISTINCT c.id), "
            "COUNT(DISTINCT c.source_file) "
            "FROM chunk_entities e JOIN chunks c ON c.id = e.chunk_id "
            "WHERE e.entity_value = ? COLLATE NOCASE AND e.confidence >= ? "
        )
        params: list = [value, min_confidence]
        if entity_type:
            query += "AND e.entity_type = ? "
            params.append(entity_type)
        # Fixed internal fragments; caller values are bound.
        query += f"AND {scope_sql} GROUP BY e.entity_type ORDER BY 3 DESC, 1"  # nosec B608
        params.extend(scope_params)
        async with self._lease_read_db() as db:
            rows = db.execute(query, params).fetchall()
        return [
            {"entity_type": r[0], "entity_value": r[1], "chunks": r[2], "sources": r[3]}
            for r in rows
        ]

    async def suggest_entity_nodes(
        self,
        value: str,
        entity_type: str | None = None,
        *,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        as_of_unix: int | None = None,
        min_confidence: float = 0.0,
        limit: int = 5,
    ) -> list[dict]:
        """Graph nodes whose value contains ``value``, most-mentioned first.

        The "did you mean" for a value ``resolve_entity_nodes`` did not find.
        It reads behind the same boundary fragment, validity window included,
        so it cannot name an entity the graph would then refuse to resolve —
        ``search_entities`` has no window and would offer one that only a
        retired note mentions.
        """
        scope_sql, scope_params = self._entity_graph_scope_sql(
            namespace_filter, scope_filter, project_context_root, as_of_unix
        )
        query = (
            "SELECT e.entity_type, MIN(e.entity_value), COUNT(DISTINCT c.id) "
            "FROM chunk_entities e JOIN chunks c ON c.id = e.chunk_id "
            "WHERE e.entity_value LIKE ? ESCAPE '\\' AND e.confidence >= ? "
        )
        params: list = [f"%{escape_like(value)}%", min_confidence]
        if entity_type:
            query += "AND e.entity_type = ? "
            params.append(entity_type)
        query += (
            f"AND {scope_sql} "  # nosec B608
            "GROUP BY e.entity_type, lower(e.entity_value) "
            "ORDER BY 3 DESC, 1, 2 LIMIT ?"
        )
        params.extend(scope_params)
        params.append(limit)
        async with self._lease_read_db() as db:
            rows = db.execute(query, params).fetchall()
        return [{"entity_type": r[0], "entity_value": r[1], "chunks": r[2]} for r in rows]

    @staticmethod
    def _entity_neighbor_from_where(
        entity_type: str,
        value: str,
        neighbor_types: list[str] | None,
        min_confidence: float,
        scope_sql: str,
        scope_params: list,
    ) -> tuple[str, list]:
        """``FROM … WHERE …`` shared by the neighbour list and its count."""
        from memtomem.storage.sqlite_helpers import placeholders

        sql = (
            "FROM chunk_entities a "
            "JOIN chunk_entities b ON b.chunk_id = a.chunk_id "
            "JOIN chunks c ON c.id = a.chunk_id "
            "WHERE a.entity_type = ? AND a.entity_value = ? COLLATE NOCASE "
            "AND a.confidence >= ? AND b.confidence >= ? "
            "AND NOT (b.entity_type = a.entity_type "
            "AND b.entity_value = a.entity_value COLLATE NOCASE) "
        )
        params: list = [entity_type, value, min_confidence, min_confidence]
        if neighbor_types:
            sql += f"AND b.entity_type IN ({placeholders(len(neighbor_types))}) "
            params.extend(neighbor_types)
        sql += f"AND {scope_sql} "
        params.extend(scope_params)
        return sql, params

    async def count_entity_neighbors(
        self,
        entity_type: str,
        value: str,
        *,
        neighbor_types: list[str] | None = None,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        as_of_unix: int | None = None,
        min_confidence: float = 0.0,
    ) -> int:
        """How many neighbours ``get_entity_neighbors`` would list with no limit.

        What lets a caller that got a full page say "15 of 46" instead of
        passing the page off as the whole neighbourhood.
        """
        scope_sql, scope_params = self._entity_graph_scope_sql(
            namespace_filter, scope_filter, project_context_root, as_of_unix
        )
        from_where, params = self._entity_neighbor_from_where(
            entity_type, value, neighbor_types, min_confidence, scope_sql, scope_params
        )
        # Fixed internal fragments; caller values are bound.
        query = (
            "SELECT COUNT(*) FROM (SELECT 1 "  # nosec B608
            f"{from_where}GROUP BY b.entity_type, lower(b.entity_value))"
        )
        async with self._lease_read_db() as db:
            row = db.execute(query, params).fetchone()
        return int(row[0])

    async def get_entity_neighbors(
        self,
        entity_type: str,
        value: str,
        *,
        neighbor_types: list[str] | None = None,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        as_of_unix: int | None = None,
        min_confidence: float = 0.0,
        limit: int = 20,
        pin: tuple[str, str] | None = None,
    ) -> list[dict]:
        """Entities mentioned in the same chunk as ``(entity_type, value)``.

        Ranked by how many distinct chunks carry both, then by how many
        distinct files, then by name so the order is total. ``first_seen`` /
        ``last_seen`` are the oldest and newest ``created_at`` among those
        chunks.

        ``pin`` names one neighbour — ``(entity_type, lowercased value)`` — to
        sort ahead of that ranking when it is a neighbour at all. A path search
        pins its goal, so a ``limit`` smaller than the neighbourhood can never
        hide a direct link to it behind stronger ones.
        """
        scope_sql, scope_params = self._entity_graph_scope_sql(
            namespace_filter, scope_filter, project_context_root, as_of_unix
        )
        from_where, params = self._entity_neighbor_from_where(
            entity_type, value, neighbor_types, min_confidence, scope_sql, scope_params
        )
        order = "4 DESC, 5 DESC, 1, 2"
        if pin is not None:
            order = f"(b.entity_type = ? AND lower(b.entity_value) = ?) DESC, {order}"
            params.extend(pin)
        # Fixed internal fragments; caller values are bound.
        query = (
            "SELECT b.entity_type, lower(b.entity_value), MIN(b.entity_value), "  # nosec B608
            "COUNT(DISTINCT c.id), COUNT(DISTINCT c.source_file), "
            "MIN(c.created_at), MAX(c.created_at) "
            f"{from_where}"
            "GROUP BY b.entity_type, lower(b.entity_value) "
            f"ORDER BY {order} LIMIT ?"
        )
        params.append(limit)
        async with self._lease_read_db() as db:
            rows = db.execute(query, params).fetchall()
        return [
            {
                "entity_type": r[0],
                "key": r[1],
                "entity_value": r[2],
                "chunks": r[3],
                "sources": r[4],
                "first_seen": r[5],
                "last_seen": r[6],
            }
            for r in rows
        ]

    async def get_entity_edge_evidence(
        self,
        a: tuple[str, str],
        b: tuple[str, str],
        *,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        as_of_unix: int | None = None,
        min_confidence: float = 0.0,
        limit: int = 2,
    ) -> list[dict]:
        """The chunks that mention both ``a`` and ``b``, newest first."""
        scope_sql, scope_params = self._entity_graph_scope_sql(
            namespace_filter, scope_filter, project_context_root, as_of_unix
        )
        query = (
            "SELECT DISTINCT c.id, c.source_file, c.start_line, c.end_line, c.content, "
            "c.created_at "
            "FROM chunk_entities a "
            "JOIN chunk_entities b ON b.chunk_id = a.chunk_id "
            "JOIN chunks c ON c.id = a.chunk_id "
            "WHERE a.entity_type = ? AND a.entity_value = ? COLLATE NOCASE "
            "AND b.entity_type = ? AND b.entity_value = ? COLLATE NOCASE "
            "AND a.confidence >= ? AND b.confidence >= ? "
            f"AND {scope_sql} "  # nosec B608
            "ORDER BY c.created_at DESC, c.id LIMIT ?"
        )
        params = [a[0], a[1], b[0], b[1], min_confidence, min_confidence, *scope_params, limit]
        async with self._lease_read_db() as db:
            rows = db.execute(query, params).fetchall()
        return [
            {
                "chunk_id": r[0],
                "source_file": r[1],
                "start_line": r[2],
                "end_line": r[3],
                "content_preview": " ".join((r[4] or "").split())[:160],
                "created_at": r[5],
            }
            for r in rows
        ]
