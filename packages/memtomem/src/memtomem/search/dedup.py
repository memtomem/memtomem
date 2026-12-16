"""Deduplication scanner: exact (content_hash) and near (dense vector) duplicate detection."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING
from uuid import UUID

from memtomem.models import Chunk
from memtomem.storage.base import WRITER_WAIT_S

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

    from memtomem.models import ChunkMetadata, ChunkTopology, NamespaceFilter
    from memtomem.storage.base import StorageBackend, VisiblePool


#: Stored metadata two chunks with the same body can still differ on, in the
#: order ``differing_fields`` reports them.
DIFFERING_FIELDS = ("heading", "namespace", "scope", "project_root", "tags", "validity")

#: Default storage dense score, 1/(1+L2), at or above which the near phase reports a pair.
DEFAULT_NEAR_THRESHOLD = 0.92


def differing_fields(a: ChunkMetadata, b: ChunkMetadata) -> tuple[str, ...]:
    """Names from ``DIFFERING_FIELDS`` whose stored values differ between *a* and *b*.

    A comparison, not a verdict: an empty result says the two records carry the
    same metadata, not that either may be removed.
    """
    same = {
        "heading": a.heading_hierarchy == b.heading_hierarchy,
        "namespace": a.namespace == b.namespace,
        "scope": a.scope == b.scope,
        "project_root": a.project_root == b.project_root,
        "tags": set(a.tags) == set(b.tags),
        "validity": (a.valid_from_unix, a.valid_to_unix) == (b.valid_from_unix, b.valid_to_unix),
    }
    return tuple(name for name in DIFFERING_FIELDS if not same[name])


def parse_scan_cursor(after: object) -> UUID | None:
    """The chunk id a caller gave as a scan's ``after``; ``None`` is no cursor.

    Every form ``UUID`` reads is accepted and comes back as the one id it
    names, so the cursor compares with stored ids whatever case or punctuation
    it was typed in. The id need not be stored. ``ValueError`` otherwise, with
    a message a surface can show as is.
    """
    if after is None:
        return None
    if isinstance(after, str):
        try:
            return UUID(after)
        except ValueError:
            pass
    raise ValueError(f"after must be a chunk id, got {after!r}")


@dataclass(frozen=True)
class DedupCandidate:
    chunk_a: Chunk  # older / keep-preferred chunk
    chunk_b: Chunk  # duplicate candidate
    # 1.0 for exact duplicates; otherwise the storage dense score 1/(1+L2),
    # which is monotonic in closeness but not a cosine similarity.
    score: float
    exact: bool  # True when content_hash matches


@dataclass(frozen=True)
class DedupCoverage:
    """What one scan actually looked at. Describes the selected pool only.

    A scan reads at most ``max_scan`` chunks, so an empty candidate list never
    means "nothing in the store"; near-phase neighbours can still come from
    outside the pool. With an ``offset`` it does not mean "nothing in this
    pool" either: ``pairs_found`` says how many pairs the pool has.

    The pool is the first ``max_scan`` visible chunks in ascending id order
    with an id above ``after`` (from the start without one). ``next_after``
    is the cursor that selects the chunks after this pool, so a store is
    walked in bounded steps. A walk is not one unbounded scan: the exact phase
    groups one pool at a time, and a pair whose members sit in different
    pools can be reported once from each.
    """

    pool: int  # chunks selected for the scan (the exact phase's input)
    eligible: int  # visible chunks in the store
    near_search_enabled: bool  # False for a BM25-only store
    probed: int  # pool chunks searched with their stored vector
    # Pool chunks the vector lookup returned nothing for: not vectorised yet, or
    # a stored vector that could not be decoded. They are not probed.
    without_vector: int
    # Pairs left out because both members are read-only chunks of one source
    # (see ``same_source_read_only``). Counted once per pair, before ``limit``.
    same_source_read_only: int = 0
    # Pairs the scan kept before ``offset`` and ``limit`` cut the list. Above
    # the number returned, the rest are not reachable by moving the cursor on:
    # the same pool has to be scanned again with a higher ``limit`` or an
    # ``offset``. A smaller ``max_scan`` selects another pool, whose exact phase
    # can report other pairs.
    pairs_found: int = 0
    after: UUID | None = None  # the cursor this scan started after
    # Visible chunks above the pool's last id, in the snapshot the pool was
    # read from. Zero means this scan reached the end of the store.
    remaining: int = 0
    next_after: UUID | None = None  # the pool's last id while ``remaining`` > 0
    source_twins: int = 0  # omitted pairs under two keys for one file (#3408)


def same_source_read_only(a: Chunk, b: Chunk) -> bool:
    """Both chunks are stored read-only and come from the same stored source.

    Such a pair cannot be resolved: ``mem_delete`` and ``mem_dedup_remove``
    refuse a read-only member, and a store-only merge would drop one slice of
    a file nothing here can rewrite (a near pair's slices hold different text)
    until that file's next index pass. A minified JSON file sliced by
    ``chunk_json`` pairs with itself hundreds of times (#3418). Read-only pairs
    across two sources, and pairs with a writable member, are kept.
    """
    return (
        a.metadata.source_read_only
        and b.metadata.source_read_only
        # Windows Path equality folds case even in case-sensitive directories.
        and str(a.metadata.source_file) == str(b.metadata.source_file)
    )


def _without_source_twins(pairs: list[DedupCandidate]) -> list[DedupCandidate]:
    """Check each distinct pair of stored paths once per scan, off the event loop.

    Keep repeated passages under the very same key. Only a second spelling
    confirmed by file identity is the storage duplication from #3408.
    """
    from memtomem.storage.sqlite_helpers import source_twins

    checked: dict[tuple[str, str], bool] = {}
    kept = []
    for pair in pairs:
        a = str(pair.chunk_a.metadata.source_file)
        b = str(pair.chunk_b.metadata.source_file)
        if a != b:
            keys = (a, b) if a < b else (b, a)
            if keys not in checked:
                checked[keys] = bool(source_twins(a, [b]))
            if checked[keys]:
                continue
        kept.append(pair)
    return kept


class DedupScanner:
    def __init__(self, storage: StorageBackend) -> None:
        # Storage only. The near phase searches with vectors already stored for
        # each chunk, so a scan never reaches an embedder and has no model
        # generation to pin across an embedding swap (#2180/#2199 no longer
        # apply); the storage object itself is shared across such swaps.
        self._storage = storage

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def scan(
        self,
        threshold: float = DEFAULT_NEAR_THRESHOLD,
        limit: int = 100,
        max_scan: int = 500,
        after: UUID | None = None,
    ) -> list[DedupCandidate]:
        """Return duplicate candidate pairs (dry-run, no mutations).

        See :meth:`scan_with_coverage`; this drops the coverage report.
        """
        candidates, _ = await self.scan_with_coverage(threshold, limit, max_scan, after)
        return candidates

    async def scan_with_coverage(
        self,
        threshold: float = DEFAULT_NEAR_THRESHOLD,
        limit: int = 100,
        max_scan: int = 500,
        after: UUID | None = None,
        offset: int = 0,
    ) -> tuple[list[DedupCandidate], DedupCoverage]:
        """Return duplicate candidate pairs and what the scan covered.

        The pool is the first *max_scan* visible chunks in ascending id order
        whose id is above *after* (an exclusive cursor; from the start without
        one). The coverage's ``next_after`` continues from this pool.
        Phase 1 groups the pool by content_hash.
        Phase 2 searches each of those chunks with its stored vector. Chunks
        without one are counted in the coverage, not probed: re-embedding them
        here would need an embedder, and re-embedding bare ``content`` did not
        reproduce the stored ``retrieval_content`` vectors (it found candidates
        for 2 of 62 chunks that stored vectors found on a real E5 store).
        Results are sorted: exact duplicates first, then by score descending.

        The first *offset* pairs of that list are skipped and *limit* applies
        to the rest, so a pool with more pairs than one call returns is listed
        by scanning it again with the next offset. Two such pages line up only
        when both scans produce the same list. The exact pairs come first and
        their order follows the pool after filtering file aliases. The near
        pairs depend on which neighbours the vector search keeps when several sit at an
        equal distance at its cut, a choice it does not promise
        (``dense_search``); a near pair that enters or leaves the list between
        two scans shifts the positions of the pairs after it.

        Raises ``ValueError``, before anything is read, for a *max_scan* or
        *limit* below 1, for an *offset* below 0, and for a *threshold* outside
        0 to 1 (NaN included).
        """
        if max_scan < 1:
            raise ValueError(f"max_scan must be at least 1, got {max_scan}")
        # ``candidates[:limit]`` would list nothing for 0 and cut pairs from the
        # end for a negative limit. With a NaN threshold ``score < threshold``
        # is always false, so the near phase would skip no pair on score.
        if limit < 1:
            raise ValueError(f"limit must be at least 1, got {limit}")
        if offset < 0:
            raise ValueError(f"offset must be at least 0, got {offset}")
        if not 0.0 <= threshold <= 1.0:
            raise ValueError(f"threshold must be between 0 and 1, got {threshold}")
        selected = await self._select_pool(max_scan, after)
        all_chunks, eligible = selected.chunks, selected.visible
        remaining = selected.above_cursor - len(all_chunks)

        # A pair is recorded in ``seen`` whether it is kept or left out, so no
        # later phase or reverse probe reaches it again; ``omitted`` holds the
        # left-out ones, so each is counted once.
        seen: set[frozenset] = set()
        omitted: set[frozenset] = set()
        candidates: list[DedupCandidate] = []

        # Phase 1: exact duplicates
        candidates.extend(self._find_exact_duplicates(all_chunks, seen, omitted))

        # Phase 2: near duplicates over the same pool
        near, coverage = await self._find_near_duplicates(
            all_chunks, eligible, threshold, seen, omitted
        )
        candidates.extend(near)

        # Both phases can find twins, including a neighbour outside the pool.
        # Remove them before paging so they consume neither a slot nor an offset.
        found = len(candidates)
        if candidates:
            candidates = await asyncio.to_thread(_without_source_twins, candidates)

        # Exact first, then by score descending
        candidates.sort(key=lambda c: (not c.exact, -c.score))

        return candidates[offset : offset + limit], replace(
            coverage,
            same_source_read_only=len(omitted),
            source_twins=found - len(candidates),
            pairs_found=len(candidates),
            after=after,
            remaining=remaining,
            # The pool is in id order, so its last chunk is the cursor.
            next_after=all_chunks[-1].id if remaining > 0 else None,
        )

    async def member_evidence(
        self, candidates: Sequence[DedupCandidate]
    ) -> dict[UUID, tuple[Chunk, ChunkTopology]]:
        """The current row and topology of every member of *candidates*.

        One storage read for all pairs. A member absent from the result was
        deleted, or its source became hidden, after the scan read it. Render a
        member from the chunk returned here, not from the candidate's: the id
        survives a re-index that changes the heading or the line range.
        """
        ids = dict.fromkeys(c.id for pair in candidates for c in (pair.chunk_a, pair.chunk_b))
        return await self._storage.get_chunks_with_topology(list(ids))

    async def merge(self, keep_id: UUID, delete_ids: list[UUID], dry_run: bool = False) -> int:
        """Merge duplicate chunks: keep *keep_id*, delete *delete_ids*.

        The tags of all deleted chunks are unioned into the kept chunk.
        Returns the number of chunks that were (or would be) deleted.

        When ``dry_run`` is True, no writes are performed: neither the
        tag-merge upsert on ``keep_id`` nor the deletion of ``delete_ids``.
        The return value is the count of ``delete_ids`` that resolve to
        existing chunks — the same value the non-dry path's
        ``storage.delete_chunks`` would return. It does not promise that the
        apply succeeds: a refusal decided by the delete itself (below) shows
        only there.

        A repeated id counts once. ``ValueError`` when ``keep_id`` is also in
        ``delete_ids``, when any chunk's source is held, or when the delete
        would take the kept chunk with it (the last chunk of a source whose
        consolidation-policy summary is the keeper); nothing is written then.
        """
        if not delete_ids:
            return 0
        # The same list drives the preview count, the tag union and the delete.
        delete_ids = list(dict.fromkeys(delete_ids))
        if keep_id in delete_ids:
            raise ValueError("keep_id is also listed in delete_ids; the kept chunk is not deleted")

        if dry_run:
            # Writes nothing, so it has no write to protect and does not take
            # the write lock; the apply below repeats every check under it.
            chunks_map = await self._storage.get_chunks_batch([keep_id, *delete_ids])
            if keep_id not in chunks_map:
                return 0
            await self._refuse_hidden(chunks_map)
            return sum(1 for d in delete_ids if d in chunks_map)

        # One write transaction from the read to the delete. A held row is
        # retained for recovery, not a candidate to keep or merge away, and a
        # scan result may be stale; checked beside the writes, a hold committed
        # after the check would still lose its rows to the delete. Reading
        # under the lock also keeps a concurrent tag edit on the keeper from
        # being overwritten by the merged tags.
        async with self._storage.transaction(wait=WRITER_WAIT_S):
            chunks_map = await self._storage.get_chunks_batch([keep_id, *delete_ids])
            keep_chunk = chunks_map.get(keep_id)
            if keep_chunk is None:
                return 0
            await self._refuse_hidden(chunks_map)

            # Collect tags from chunks being deleted
            merged_tags: set[str] = set(keep_chunk.metadata.tags)
            for del_id in delete_ids:
                del_chunk = chunks_map.get(del_id)
                if del_chunk is not None:
                    merged_tags.update(del_chunk.metadata.tags)

            # Update keep chunk if tags changed
            if merged_tags != set(keep_chunk.metadata.tags):
                # ``replace`` rather than a field-by-field rebuild: this merge
                # only changes tags, and enumerating the fields silently dropped
                # every one added since it was written (overlap, validity
                # window, scope, project_root — and ``origin``, whose loss would
                # leave a consolidation summary unowned and fail its next
                # regeneration closed, #2161). A new metadata field must not
                # need an edit here.
                new_meta = replace(keep_chunk.metadata, tags=tuple(sorted(merged_tags)))
                updated = Chunk(
                    content=keep_chunk.content,
                    metadata=new_meta,
                    id=keep_chunk.id,
                    content_hash=keep_chunk.content_hash,
                    embedding=keep_chunk.embedding,
                    created_at=keep_chunk.created_at,
                    updated_at=datetime.now(timezone.utc),
                )
                await self._storage.upsert_chunks([updated])

            # The delete is final, so a source it empties is cleaned up now,
            # as it was when this delete ran outside a transaction.
            deleted = await self._storage.delete_chunks(delete_ids, finalize_emptied=True)
            # That cleanup can take the keeper too: emptying a source removes
            # its consolidation-policy summary. Checked after the delete rather
            # than predicted, so a cascade added there later is caught as well;
            # raising rolls back the tag merge and the delete together.
            if keep_id not in await self._storage.get_chunks_batch([keep_id]):
                raise ValueError(
                    "merging would delete the kept chunk too (the delete's cleanup removed it); "
                    "nothing was merged"
                )
            return deleted

    async def _refuse_hidden(self, chunks_map: dict[UUID, Chunk]) -> None:
        # The scan's rule (``exclude_hidden``): a held or pending source, and a
        # consolidation-policy summary whose parent is one.
        for chunk in chunks_map.values():
            if await self._storage.is_source_hidden(chunk.metadata.source_file):
                raise ValueError("Cannot merge chunks from a held source")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _select_pool(self, max_scan: int, after: UUID | None = None) -> VisiblePool:
        """The first *max_scan* visible chunks by id above *after*, with the counts.

        Id order depends on the stored rows only, so two processes scanning one
        store select the same pool. It is also an input to the result: where
        timestamps tie, the stable sorts below keep the pool's order. The
        cursor goes to storage as ``str(UUID)``, the form ids are stored in.
        """
        return await self._storage.list_visible_chunks_by_id(
            max_scan, None if after is None else str(after)
        )

    def _find_exact_duplicates(
        self, chunks: list[Chunk], seen: set[frozenset], omitted: set[frozenset]
    ) -> list[DedupCandidate]:
        hash_groups: dict[str, list[Chunk]] = defaultdict(list)
        for chunk in chunks:
            hash_groups[chunk.content_hash].append(chunk)

        candidates: list[DedupCandidate] = []
        for group in hash_groups.values():
            if len(group) < 2:
                continue
            group.sort(key=lambda c: c.created_at)  # oldest = keep
            keep = group[0]
            for dup in group[1:]:
                pair: frozenset = frozenset([keep.id, dup.id])
                if pair in seen:
                    continue
                seen.add(pair)
                if same_source_read_only(keep, dup):
                    omitted.add(pair)
                    continue
                candidates.append(DedupCandidate(chunk_a=keep, chunk_b=dup, score=1.0, exact=True))
        return candidates

    async def _find_near_duplicates(
        self,
        chunks: list[Chunk],
        eligible: int,
        threshold: float,
        seen: set[frozenset],
        omitted: set[frozenset],
    ) -> tuple[list[DedupCandidate], DedupCoverage]:
        candidates: list[DedupCandidate] = []
        enabled = getattr(self._storage, "dense_enabled", True) is not False
        if not chunks or not enabled:
            return candidates, DedupCoverage(
                pool=len(chunks),
                eligible=eligible,
                near_search_enabled=enabled,
                probed=0,
                without_vector=0,
            )

        # The vectors the chunks are stored with. Ingress embeds
        # ``retrieval_content``, so a fresh embedding of ``content`` would land
        # somewhere else and miss most real neighbours.
        stored = await self._storage.get_embeddings_for_chunks([str(c.id) for c in chunks])
        probed = without_vector = 0

        for chunk in chunks:
            embedding = stored.get(str(chunk.id))
            if embedding is None:
                without_vector += 1
                continue
            probed += 1
            # ADR-0011 PR-D round 11: per-chunk project context. Each
            # chunk only finds duplicates in its OWN project tier —
            # passing ``chunk.metadata.project_root`` (None for
            # user-tier rows) honours the always-on storage scope
            # filter without cross-project leakage. Without this,
            # the dedup pass would silently drop project-tier
            # candidates whenever the scanner is invoked outside a
            # cwd-resolved project context (e.g. from the web admin
            # endpoint).
            results = await self._storage.dense_search(
                embedding,
                top_k=6,
                path_visibility=True,
                project_context_root=chunk.metadata.project_root,
            )
            for r in results:
                if r.chunk.id == chunk.id:
                    continue
                if r.score < threshold:
                    continue
                pair: frozenset = frozenset([chunk.id, r.chunk.id])
                if pair in seen:
                    continue
                seen.add(pair)
                if same_source_read_only(chunk, r.chunk):
                    omitted.add(pair)
                    continue
                # Older chunk becomes chunk_a (keep candidate)
                if chunk.created_at <= r.chunk.created_at:
                    chunk_a, chunk_b = chunk, r.chunk
                else:
                    chunk_a, chunk_b = r.chunk, chunk
                candidates.append(
                    DedupCandidate(chunk_a=chunk_a, chunk_b=chunk_b, score=r.score, exact=False)
                )
        return candidates, DedupCoverage(
            pool=len(chunks),
            eligible=eligible,
            near_search_enabled=True,
            probed=probed,
            without_vector=without_vector,
        )


@dataclass(frozen=True)
class StoredNeighbour:
    chunk: Chunk
    # The storage dense score (``1/(1+L2)`` on SQLite): bounded and comparable
    # across stores, unlike a search result's score, which may be a rerank logit
    # or an RRF sum depending on the pipeline configuration (#2934).
    score: float


#: Ceiling on one widened retry of a probe (see ``nearest_stored_neighbours``).
_STORED_NEIGHBOUR_POOL_CAP = 200


async def nearest_stored_neighbours(
    storage: StorageBackend,
    probe_ids: Sequence[UUID],
    *,
    exclude_ids: Collection[UUID],
    per_probe_k: int,
    namespace_filter: NamespaceFilter | None,
    project_context_root: Path | None,
    as_of_unix: int,
) -> list[StoredNeighbour]:
    """Existing chunks nearest the stored vectors of ``probe_ids``.

    Probes with the vectors the chunks were indexed with, so both sides of the
    comparison are passage embeddings (a fresh query-side embedding would not
    be, #2461). ``dense_search`` applies the namespace filter, the scope context
    and the held/pending-source rule in SQL; validity is checked here, the way
    the search pipeline's validity stage does.

    ``exclude_ids`` are dropped before the per-probe cut, and each probe asks
    for that many extra rows, so excluded chunks cannot fill the pool. When
    invalid rows still leave fewer than ``per_probe_k`` neighbours from a full
    pool, the probe is retried once with a wider pool.

    Each neighbour appears once, with its best score over all probes, sorted by
    score descending. A probe with no stored vector is skipped. Returns ``[]``
    on a store without vectors. Failures propagate.
    """
    if not probe_ids or getattr(storage, "dense_enabled", True) is False:
        return []
    from memtomem.search.visibility import chunk_valid_at

    excluded = set(exclude_ids)
    stored = await storage.get_embeddings_for_chunks([str(i) for i in probe_ids])
    best: dict[UUID, StoredNeighbour] = {}
    for probe_id in probe_ids:
        embedding = stored.get(str(probe_id))
        if embedding is None:
            continue
        pool = per_probe_k + len(excluded)
        widened = min(pool * 4, _STORED_NEIGHBOUR_POOL_CAP)
        for attempt in (pool, widened) if widened > pool else (pool,):
            results = await storage.dense_search(
                embedding,
                top_k=attempt,
                namespace_filter=namespace_filter,
                project_context_root=project_context_root,
            )
            eligible = [
                r
                for r in results
                if r.chunk.id not in excluded and chunk_valid_at(r.chunk.metadata, as_of_unix)
            ]
            if len(results) < attempt or len(eligible) >= per_probe_k:
                break
        for r in eligible[:per_probe_k]:
            seen = best.get(r.chunk.id)
            if seen is None or r.score > seen.score:
                best[r.chunk.id] = StoredNeighbour(chunk=r.chunk, score=r.score)
    return sorted(best.values(), key=lambda n: n.score, reverse=True)
