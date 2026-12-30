"""Storage backend protocol."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Iterable, Protocol, Sequence
from uuid import UUID

from memtomem.embedding.identity import EmbeddingIdentity
from memtomem.models import (
    Chunk,
    ChunkLink,
    ChunkTopology,
    NamespaceFilter,
    ScopeFilter,
    SearchResult,
)


@dataclass(frozen=True)
class ChunkAuditRow:
    """Minimal chunk fields needed for a full-scope privacy audit walk.

    Returned by :meth:`StorageBackend.iter_chunks_for_audit`. Holds only
    the fields the rescan command actually reads — ``content`` for the
    guard scan, ``chunk_id`` / ``source`` / ``scope`` / ``project_root``
    for the violation report. Kept distinct from :class:`memtomem.models.Chunk`
    so the audit enumerator can stream rows without paying for the full
    ``_row_to_chunk`` decode (tags JSON, heading hierarchy, embedding
    lookup, etc.).
    """

    chunk_id: str
    source: Path
    content: str
    scope: str
    project_root: Path | None


@dataclass(frozen=True, slots=True)
class ContextWindowRows:
    """One anchor's context window, from :meth:`StorageBackend.get_context_windows`.

    ``before`` / ``after`` are the anchor's *physical* neighbours in
    ``(start_line, rowid)`` order. Storage drops only the source-hold rows
    from them: a row withheld by a redaction hold always, and with
    ``hide_unavailable`` a row under any other source hold or a pending check
    (#3114). It drops them after choosing the physical window, so a dropped
    row shrinks the window rather than being replaced by a distant one. The
    other visibility rules (namespace, scope, validity) are left to the
    caller, which screens the rows with
    :func:`memtomem.search.visibility.neighbor_visible` to the same effect.

    The two counts are the visibility-screened accounting the caller reports,
    source-hold screen included, and both **exclude the anchor itself** — the
    caller adds it back unconditionally, because a chunk that is being returned
    is part of the set the position describes even when the neighbour rules
    would hide it (#2236).
    Keeping the anchor out of the SQL count is what makes that carve-out
    arithmetic rather than a second opinion: nothing can double-count it, and
    the Python predicate never has to agree with the SQL about the anchor.
    """

    #: Physical predecessors, ascending, at most ``window`` of them.
    before: list[Chunk]
    #: Physical successors, ascending, at most ``window`` of them.
    after: list[Chunk]
    #: Visible chunks strictly before the anchor. Ordinal = this + 1.
    visible_before: int
    #: Visible chunks in the file, anchor excluded. Total = this + 1.
    visible_total_excluding_anchor: int


@dataclass(frozen=True, slots=True)
class ChunkKeyRow:
    """One stored chunk's place under the content uniqueness index.

    Returned by :meth:`StorageBackend.get_chunk_rows_by_hashes`. With the
    row's ``content_hash`` these are the columns of
    ``UNIQUE(namespace, source_file, content_hash, start_line)``, so an
    import can tell which of several rows holding the same text a record is,
    and which key an update would move a row onto. ``source_file`` is the
    stored string, already in :func:`memtomem.storage.sqlite_helpers.norm_path`
    form.
    """

    id: UUID
    namespace: str
    source_file: str
    start_line: int
    scope: str = "user"
    project_root: str | None = None


@dataclass(frozen=True, slots=True)
class VisiblePool:
    """One bounded read of the visible chunks in ascending id order.

    Returned by :meth:`StorageBackend.list_visible_chunks_by_id`. The three
    fields describe one snapshot.
    """

    chunks: list[Chunk]
    visible: int  # visible chunks in the store
    # Visible chunks with an id above the cursor the read was given: all of
    # them without a cursor. Never fewer than ``len(chunks)``.
    above_cursor: int


@dataclass(frozen=True, slots=True)
class NamespaceRenameResult:
    """Outcome of :meth:`StorageBackend.rename_namespace`.

    A bare row count could not express the whole outcome: a namespace
    registered through ``set_namespace_meta`` but never written to has no
    chunks at all, so ``chunks_moved == 0`` while its metadata row *was*
    renamed — "0" never meant "nothing changed". Each flag names one
    thing that happened so callers can phrase the result honestly.
    """

    #: Rows rewritten in ``chunks``. Zero is a legitimate success.
    chunks_moved: int
    #: The source's ``namespace_metadata`` row moved to the new name.
    #: False both when the source had no metadata row and when the row
    #: was dropped in favour of an existing target row (merge).
    metadata_renamed: bool
    #: The target already existed and ``merge=True`` consolidated into it.
    merged: bool
    #: Source chunks the target already held (same file, content hash and
    #: start line) and which were therefore deleted rather than moved —
    #: ``chunks`` is UNIQUE on that key. Only ever non-zero on a merge.
    duplicates_dropped: int = 0


@dataclass(frozen=True, slots=True)
class NamespaceAssignResult:
    """Outcome of :meth:`StorageBackend.assign_namespace`.

    Assignment can explicitly consolidate duplicate chunks instead of moving
    them, so one integer cannot distinguish rows rewritten from rows deleted.
    """

    #: Selected non-target rows whose namespace was rewritten.
    chunks_moved: int
    #: Selected duplicate rows removed during an explicit merge.
    duplicates_dropped: int = 0


@dataclass(frozen=True, slots=True)
class NamespaceChunkCandidate:
    """A chunk row frozen for a coordinated namespace mutation.

    ``chunk_id`` alone is not enough for compare-and-swap: a concurrent
    migration can keep the id while changing either its source lock key or its
    namespace. ``source_file_text`` preserves the exact persisted SQLite TEXT;
    converting it through :class:`Path` can normalize legacy spellings such as
    ``foo//bar`` and make an otherwise unchanged row fail CAS forever. Raw
    storage writers verify all three persisted fields in one transaction.
    """

    chunk_id: UUID
    source_file: Path
    source_file_text: str
    namespace: str


@dataclass(frozen=True, slots=True)
class SearchMetadataFilter:
    """Exact metadata constraints applied before retrieval limits.

    ``tags_any`` is the one field whose *enforcement point* differs per
    retriever (#2191). BM25 and recall compile it into SQL, so a matching
    chunk is reachable regardless of how it ranks. ``dense_search`` applies
    it in Python after vector retrieval instead: pushing a sparse tag into
    the KNN subquery would make adaptive over-fetch escalate to a full
    vector-table scan (#2184/#2221). ``tags_any`` or ``source_filter`` alone
    never triggers an exact vector fallback, so tag-only/source-only dense
    matches outside the KNN pool remain unseen.

    ``chunk_types`` and ``languages`` are pushed into SQL across BM25, recall,
    and ``dense_search`` (and re-checked in Python by ``_matches_metadata``).
    When an indexed ``SearchMetadataFilter`` SQL predicate leaves adaptive KNN
    under ``top_k`` on a store above ``VEC_MAX_KNN_K`` (4,096) and matches at
    most ``EXACT_FALLBACK_MAX_CANDIDATES`` (1,024) visible ``chunks`` rows,
    ``dense_search`` computes ``vec_distance_L2`` via ``chunks CROSS JOIN
    chunks_vec`` rowid point-lookups; ``namespace`` filters and broader
    predicates above 1,024 matching rows remain bounded by the ``VEC_MAX_KNN_K``
    KNN pool.
    """

    source_exact: tuple[str, ...] = ()
    chunk_types: tuple[str, ...] = ()
    created_from: datetime | None = None
    created_before: datetime | None = None
    # OR semantics: a chunk passes when it carries ANY of these tags.
    # Byte-exact, case-sensitive — SQLite compares json_each values under
    # BINARY collation, matching Python's set intersection.
    tags_any: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()


def _chunk_type_aliases() -> dict[str, tuple[str, ...]]:
    from memtomem.models import CODE_CHUNK_TYPES

    code_values = tuple(ct.value for ct in (sorted(CODE_CHUNK_TYPES, key=lambda item: item.value)))
    return {
        "code": code_values,
        "doc": ("markdown_section", "rst_section", "raw_text", "procedure"),
        "prose": ("markdown_section", "rst_section", "raw_text", "procedure"),
        "class": ("python_class", "code_class"),
        "function": ("python_function", "js_function", "code_function"),
    }


_LANGUAGE_ALIASES: dict[str, str] = {
    "c++": "cpp",
    "c#": "csharp",
    "chinese": "zh",
    "english": "en",
    "golang": "go",
    "japanese": "ja",
    "js": "javascript",
    "korean": "ko",
    "kt": "kotlin",
    "py": "python",
    "rb": "ruby",
    "rs": "rust",
    "sh": "bash",
    "shell": "bash",
    "ts": "typescript",
}

_PROSE_LANGUAGE_CODES: frozenset[str] = frozenset(
    {
        "ar",
        "de",
        "en",
        "es",
        "fr",
        "hi",
        "id",
        "it",
        "ja",
        "ko",
        "nl",
        "pl",
        "pt",
        "ru",
        "sv",
        "text",
        "th",
        "tr",
        "uk",
        "vi",
        "zh",
    }
)


def _iter_filter_tokens(raw: str | Sequence[str] | None) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    tokens: list[str] = []
    for item in items:
        for piece in item.split(","):
            cleaned = piece.strip()
            if cleaned:
                tokens.append(cleaned)
    return tokens


def parse_chunk_type_filter(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse comma-separated or repeatable ``chunk_type`` filters and aliases."""
    from memtomem.models import ChunkType, InvalidFilterSyntaxError

    tokens = _iter_filter_tokens(raw)
    if not tokens:
        return ()
    valid_types = {ct.value for ct in ChunkType}
    aliases = _chunk_type_aliases()
    out: list[str] = []
    for token in tokens:
        if "\x00" in token:
            raise InvalidFilterSyntaxError(f"chunk_type {token!r} contains a NUL character.")
        key = token.lower()
        if key in aliases:
            for expanded in aliases[key]:
                if expanded not in out:
                    out.append(expanded)
            continue
        if key in valid_types:
            if key not in out:
                out.append(key)
            continue
        allowed = ", ".join(sorted([*valid_types, *aliases]))
        raise InvalidFilterSyntaxError(
            f"chunk_type {token!r} is not a recognized chunk type or alias. "
            f"Accepted values: {allowed}."
        )
    return tuple(out)


def parse_language_filter(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse comma-separated or repeatable ``language`` filters and extension aliases.

    Expands ``.h`` / ``h`` to ``("c", "cpp")`` because ``.h`` headers are stored
    as either ``c`` or ``cpp`` depending on header content, and rejects unknown
    dot-extensions (such as ``.md``) or misspelled language names (such as
    ``pyhton``) with :class:`InvalidFilterSyntaxError`.
    """
    from memtomem.chunking.code_languages import (
        ALL_CODE_EXTENSIONS,
        ALL_CODE_LANGUAGES,
        language_for_extension,
    )
    from memtomem.models import InvalidFilterSyntaxError

    tokens = _iter_filter_tokens(raw)
    if not tokens:
        return ()
    valid_names = ALL_CODE_LANGUAGES | _PROSE_LANGUAGE_CODES
    out: list[str] = []

    def _add(lang: str) -> None:
        if lang not in out:
            out.append(lang)

    for token in tokens:
        if "\x00" in token:
            raise InvalidFilterSyntaxError(f"language {token!r} contains a NUL character.")
        key = token.lower()
        if key == "code":
            for lang in sorted(ALL_CODE_LANGUAGES):
                _add(lang)
            continue
        if key in {".h", "h"}:
            _add("c")
            _add("cpp")
            continue
        if key.startswith("."):
            if key not in ALL_CODE_EXTENSIONS:
                raise InvalidFilterSyntaxError(
                    f"language extension {token!r} is not a supported code extension. "
                    "Use chunk_type='doc' or source_filter for document files."
                )
            _add(language_for_extension(key))
            continue
        if key in _LANGUAGE_ALIASES:
            _add(_LANGUAGE_ALIASES[key])
            continue
        if f".{key}" in ALL_CODE_EXTENSIONS:
            _add(language_for_extension(f".{key}"))
            continue
        if key in valid_names:
            _add(key)
            continue
        raise InvalidFilterSyntaxError(
            f"language {token!r} is not a recognized language, code extension, or alias."
        )
    return tuple(out)


def parse_tag_filter(tag_filter: str | None) -> tuple[str, ...]:
    """Parse the public comma-separated ``tag_filter`` into ``tags_any``.

    Shared by the search pipeline and ``recall_chunks`` so both entry points
    agree on the edge cases: surrounding whitespace is stripped, empty
    segments are dropped, and a value that yields no tags at all (``""``,
    ``","``, ``" , "``) is a no-op filter rather than a filter that matches
    nothing — the historical behaviour of both paths. Sorted and
    de-duplicated so the bound SQL parameter is deterministic for replay.
    """
    if not tag_filter:
        return ()
    return tuple(sorted({t.strip() for t in tag_filter.split(",") if t.strip()}))


#: Seconds a ``transaction(wait=...)`` caller that opted in (#2860) waits for a
#: busy writer before ``TransactionOwnedError``. No measured hold time backs
#: the value. It is sized under two existing budgets: SQLite's own 10 s busy
#: timeout on the writer connection, which can follow the wait, and the web
#: UI's 30 s request timeout. A wait plus a full busy timeout (15 s) still fits.
WRITER_WAIT_S: float = 5.0


class StorageBackend(Protocol):
    async def initialize(self) -> None: ...
    async def close(self) -> None: ...

    # Task-affine transaction. Implementations may restrict the body to
    # operations that explicitly participate in the outer commit/rollback.
    # ``wait`` is how long a competing entry may queue for the writer; the
    # default 0 refuses at once.
    def transaction(self, *, wait: float = 0.0) -> AbstractAsyncContextManager[None]: ...

    # Chunk CRUD
    # ``source_key``: the stored key of the one file the chunks come from, written
    # as given instead of resolving each chunk's ``source_file`` (#3305).
    async def upsert_chunks(
        self, chunks: Sequence[Chunk], *, source_key: str | None = None
    ) -> int: ...
    async def update_chunk_line_ranges(self, chunks: Sequence[Chunk]) -> int: ...
    # Metadata-only sibling: rewrites the retrieval columns (tags, validity
    # window) for hash-matched chunks without touching content, vectors or
    # timestamps (#2124, #2140).
    async def update_chunk_metadata(self, chunks: Sequence[Chunk]) -> int: ...
    # ``read_writer=True`` (both reads below) reads the writer connection once no
    # other task owns it (FIFO wait of at most ``WRITER_WAIT_S``, then
    # ``TransactionOwnedError``); a task that owns ``transaction()`` reads its own
    # uncommitted state. For a read that decides a write it guards: a pool
    # connection can still serve a snapshot from before a commit (#3202, #3229).
    async def get_chunk(
        self, chunk_id: UUID, *, exclude_withheld: bool = False, read_writer: bool = False
    ) -> Chunk | None: ...
    async def get_chunks_batch(
        self,
        chunk_ids: Sequence[UUID],
        *,
        exclude_withheld: bool = False,
        read_writer: bool = False,
    ) -> dict[UUID, Chunk]: ...
    # Stored vectors keyed by ``str(chunk.id)``; ids without a usable vector are
    # omitted, and a store with no vector table returns ``{}``.
    async def get_embeddings_for_chunks(
        self, chunk_ids: Sequence[str]
    ) -> dict[str, list[float]]: ...
    async def delete_chunks(
        self, chunk_ids: Sequence[UUID], *, finalize_emptied: bool = False
    ) -> int: ...
    # ``as_stored`` on the source-keyed writes below: ``source_file`` is a key
    # read back from the store, used as is. Without it the path is normalized,
    # which resolves symlinks, so a stored key that has since become a link
    # would act on its target's rows (#2835).
    async def delete_by_source(self, source_file: Path, *, as_stored: bool = False) -> int: ...
    async def hold_source(
        self, source_file: Path, reason: str, *, as_stored: bool = False
    ) -> bool: ...
    async def hold_pending_source(self, source_file: Path, reason: str) -> bool: ...
    async def release_source_hold(
        self,
        source_file: Path,
        *,
        expected_generation: int | None = None,
        validated: bool = True,
        as_stored: bool = False,
    ) -> bool: ...
    async def release_absence_hold(self, source_key: str) -> bool: ...
    async def get_held_sources(self) -> list[Path]: ...
    async def get_hidden_source_files(self) -> set[Path]: ...
    async def is_source_hidden(self, source_file: Path) -> bool: ...
    async def is_source_held(self, source_file: Path) -> bool: ...
    async def is_source_pending(self, source_file: Path) -> bool: ...
    async def source_visibility_epoch(self) -> int: ...
    async def source_hold_generation(self, source_file: Path) -> int: ...
    async def source_hold_snapshot(
        self, source_file: Path, *, as_stored: bool = False
    ) -> int | None: ...
    def queue_source_check_sync(self, source_file: Path) -> bool: ...
    async def get_pending_source_checks(self) -> list[Path]: ...
    # Edits the file watcher could not index yet (#4047), by event path. A row is
    # deleted only by the token it was recorded or read with.
    async def defer_reindexes(self, paths: Iterable[Path]) -> str: ...
    async def get_deferred_reindexes(self) -> list[tuple[Path, str]]: ...
    async def clear_deferred_reindexes(self, settled: Iterable[tuple[Path, str]]) -> None: ...
    # The stored key a caller's path string names, matched as a string (#2835).
    async def find_source_key(self, spelling: str) -> Path | None: ...
    async def list_scopes_by_source(
        self, source_file: Path, *, as_stored: bool = False
    ) -> set[str]: ...
    async def list_scopes_by_namespace(self, namespace: str) -> set[str]: ...
    async def list_sources_by_namespace(self, namespace: str) -> list[Path]: ...
    async def update_chunks_scope_for_source(
        self,
        old_path: Path,
        new_path: Path,
        new_scope: str,
        new_project_root: Path | None,
        *,
        resolved: bool = False,
    ) -> int: ...

    # Search
    #
    # ADR-0011 §6 always-on scope-context filter: every backend that
    # serves search MUST honour ``scope_filter`` + ``project_context_root``,
    # otherwise the project-aware default merge silently degrades to a
    # cross-project union on alternate backends. Both kwargs default to
    # ``None`` so existing callers stay source-compatible; the
    # ``scope_context_sql`` helper in :mod:`memtomem.storage.sqlite_scope`
    # reflects how a SQL backend should compose the fragment.
    @property
    def dense_enabled(self) -> bool: ...

    # When ``as_of_unix`` is an explicit integer (as ``SearchPipeline.search``
    # always supplies), both ordinary and cited-path BM25 reads filter validity
    # windows before truncation. When ``as_of_unix`` is ``None`` on a direct
    # storage call, ordinary FTS reads remain unfiltered so raw validity
    # metadata round-trips intact (PR #533), whereas cited-path candidate
    # resolution evaluates at wall-clock ``time.time()`` so expired files never
    # shadow active caseless matches.
    async def bm25_search(
        self,
        query: str,
        top_k: int = 20,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        source_filter: str | None = None,
        *,
        probe_namespace: bool = False,
        as_of_unix: int | None = None,
        exclude_source_roots: tuple[Path, ...] | None = None,
        deadline: float | None = None,
    ) -> list[SearchResult]: ...
    async def dense_search(
        self,
        embedding: list[float],
        top_k: int = 20,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        source_filter: str | None = None,
        *,
        exhaustive: bool = False,
        escalate: bool = True,
        path_visibility: bool = False,
        deadline: float | None = None,
        probe_identity: EmbeddingIdentity | None = None,
    ) -> list[SearchResult]: ...

    # Metadata
    async def get_chunk_hashes(self, source_file: Path) -> dict[str, str]: ...
    # Count how many of these chunk ids have no dense vector. Declared on the
    # protocol rather than probed with ``hasattr``: an index run relies on it
    # to report the chunks it left unretrievable, and a backend that silently
    # lacked it would report "no gap" for every run.
    async def count_chunks_missing_vectors(self, chunk_ids: Sequence[str]) -> int: ...

    async def get_chunk_index_state(
        self, source_file: Path, *, as_stored: bool = False
    ) -> dict[str, tuple[str, tuple[str, ...], tuple[str, ...], int | None, int | None, str]]: ...
    async def get_chunk_rows_by_hashes(
        self, content_hashes: Sequence[str]
    ) -> dict[str, list[ChunkKeyRow]]: ...
    async def get_stats(self) -> dict[str, int]: ...
    async def get_all_source_files(self) -> set[Path]: ...
    # The first ``limit`` chunks in ascending id order with an id above
    # ``after`` (the stored id text; from the start without one), and the
    # counts they were taken from, all under the path-level hold rule and from
    # one snapshot.
    async def list_visible_chunks_by_id(
        self, limit: int, after: str | None = None
    ) -> VisiblePool: ...
    async def get_orphan_candidate_source_files(self) -> set[Path]: ...
    async def search_source_files_by_content(
        self, query: str, limit: int = 10000
    ) -> list[Path]: ...
    # ``exclude_hidden`` judges the path-level hold in the same statement;
    # ``as_stored`` matches a path read back from the store without resolving it;
    # ``exclude_consolidated`` leaves out chunks a summary already covers, before
    # the limit is applied.
    async def list_chunks_by_source(
        self,
        source_file: Path,
        limit: int | None = 50,
        *,
        exclude_hidden: bool = False,
        as_stored: bool = False,
        exclude_consolidated: bool = False,
    ) -> list[Chunk]: ...
    async def count_chunks_by_source(
        self, source_file: Path, *, exclude_hidden: bool = False, as_stored: bool = False
    ) -> int: ...
    # Whether any stored chunk of the source is a masked projection
    # (``redaction_count`` other than 0) — the raw-text routes' refusal, asked without
    # materialising the source's chunks.
    async def source_has_redacted_chunks(self, source_file: Path) -> bool: ...
    # Batch sibling of the above (#2261). Two contract points:
    #   * **Sparse** — a file with no chunks is absent, not zero — and keys are
    #     the caller's own Path objects, so two spellings that normalise to one
    #     stored path (symlink; NFC/NFD on macOS) collapse to a single entry owned by
    #     whichever was passed last. Summing the values is therefore correct.
    #   * The input is **caller-sized**, not code-sized: ``mm purge`` matches
    #     against every source in the store. An implementation must answer for
    #     an arbitrarily long sequence rather than failing on a per-query limit.
    async def count_chunks_by_sources(
        self, source_files: Sequence[Path], *, as_stored: bool = False
    ) -> dict[Path, int]: ...
    # Distinct namespaces stored for one source file — the input to the
    # issue #2005 mixed-namespace write guard.
    async def namespaces_for_source(
        self, source_file: Path, *, as_stored: bool = False
    ) -> list[str]: ...
    async def count_chunk_links_for_source(self, source_file: Path) -> int: ...
    # Context-window expansion (#2237). Listing the file and slicing in Python
    # could not survive a file longer than the listing cap: past it the anchor
    # was simply absent and the hit came back with no context at all. The
    # neighbours are a seek, and the counts are aggregates, so neither grows
    # with the file. Returns one entry per requested anchor; ``None`` means
    # that id is not a row of ``source_file`` (deleted, or re-indexed away).
    #
    # ``hide_unavailable`` has no default because it names the surface. Search
    # passes true: a neighbour under any source hold or a pending source check,
    # including a policy summary whose parent is, is neither returned nor
    # counted, as ranked search hides it (#3114). ``mem_expand`` passes false:
    # it reads by id, where only a redaction hold makes a row unreadable. A
    # row withheld by a redaction hold is left out either way.
    async def get_context_windows(
        self,
        source_file: Path,
        anchor_ids: Sequence[UUID],
        window: int,
        *,
        ns_filter: NamespaceFilter | None,
        system_prefixes: Sequence[str],
        scope_filter: ScopeFilter | None,
        project_context_root: Path | None,
        as_of_unix: int | None,
        hide_unavailable: bool,
        deadline: float | None = None,
    ) -> dict[UUID, ContextWindowRows | None]: ...
    # ``recall_chunks``'s ``chunk_ids`` restricts the recall to an explicit id
    # set while keeping every other filter this method applies — notably the
    # always-on ADR-0011 scope fragment and the ``created_at DESC`` ordering.
    # Fetching the same rows through ``get_chunks_batch`` would bypass both.
    #
    # Presence-gated, not truthiness-gated: ``chunk_ids=None`` means "no id
    # filter", while an **empty sequence** means "these zero ids" and matches
    # nothing. Passing a caller's filtered-down list must never silently widen
    # into an unfiltered scan.
    #
    # ``sum_chunk_content_chars`` returns ``(count, total_content_chars)`` for
    # the same id set + scope filter without materializing a row. The unit is
    # **characters** (SQLite ``LENGTH()`` on TEXT), matching
    # ``session_summary.max_input_chars``. It is not a bound on a formatted
    # prompt: formatting adds headers while ``str.strip()`` may remove an
    # arbitrary amount of edge whitespace. The assembled body is the
    # authoritative limit.
    async def recall_chunks(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        source_filter: str | None = None,
        limit: int = 20,
        namespace_filter: NamespaceFilter | None = None,
        tag_filter: str | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        chunk_ids: Sequence[UUID] | None = None,
    ) -> list[Chunk]: ...
    async def sum_chunk_content_chars(
        self,
        chunk_ids: Sequence[UUID],
        project_context_root: Path | None = None,
    ) -> tuple[int, int]: ...
    async def get_timeline_created_at(
        self,
        *,
        since: datetime | None = None,
        namespace_filter: NamespaceFilter | None = None,
        project_context_root: Path | None = None,
    ) -> list[str]: ...

    # Audit enumeration (independent of search / recall paths)
    #
    # ``recall_chunks`` is the UI/CLI helper — it caps at ``limit=20`` and its
    # ordering is tuned for "show me the most recent / relevant N". A full-
    # scope privacy audit (``mm mem rescan``) needs every chunk in the scope
    # streamed in a stable, paginated order with no UI-side limit. Adding a
    # separate method keeps the audit-only contract (no embedding lookup, no
    # tag decode, no per-row search post-processing) from drifting into the
    # search path. Source filtering uses exact-match + descendant-prefix only;
    # no fuzzy / substring matching.
    def iter_chunks_for_audit(
        self,
        *,
        scope: str,
        source_exact: Path | None = None,
        source_prefix: Path | None = None,
        batch_size: int = 500,
    ) -> AsyncIterator[ChunkAuditRow]: ...

    # Namespace
    async def list_namespaces(self) -> list[tuple[str, int]]: ...
    async def list_listed_namespaces(self) -> list[tuple[str, int]]: ...
    async def count_namespace_stored_and_listed(
        self, namespace: str, *, writer: bool = False
    ) -> tuple[int, int]: ...
    async def count_chunks_by_namespace(self, namespace: str) -> int: ...
    async def count_chunks_by_ns_prefix(self, prefixes: Sequence[str]) -> int: ...
    async def count_chunks_by_ns_prefix_detail(
        self,
        prefixes: Sequence[str],
        *,
        boundary: tuple[ScopeFilter | None, Path | None] | None = None,
    ) -> tuple[int, dict[str, int]]: ...
    async def delete_by_namespace(self, namespace: str) -> int: ...
    async def list_namespace_chunk_candidates(
        self,
        *,
        source_filter: str | None = None,
        namespace: str | None = None,
        exclude_namespace: str | None = None,
    ) -> list[NamespaceChunkCandidate]: ...
    async def rename_namespace(
        self,
        old: str,
        new: str,
        *,
        merge: bool = False,
        candidates: Sequence[NamespaceChunkCandidate] | None = None,
    ) -> NamespaceRenameResult: ...

    # Tags
    async def get_tag_counts(
        self,
        *,
        project_context_root: Path | None = None,
        scope_filter: ScopeFilter | None = None,
        namespace_filter: NamespaceFilter | None = None,
    ) -> list[tuple[str, int]]: ...
    async def list_chunks_by_tag(self, tag: str, limit: int = 10) -> list[Chunk]: ...
    async def count_chunks_by_tag(self, tag: str) -> int: ...
    async def count_chunks_by_any_tag(self, tags: Sequence[str]) -> int: ...
    async def rename_tag(self, old_tag: str, new_tag: str) -> int: ...
    async def delete_tag(self, tag: str) -> int: ...
    async def merge_tags(self, sources: Sequence[str], target: str) -> int: ...
    async def set_chunk_tags(
        self, chunk_id: UUID, tags: Sequence[str], *, only_if_untagged: bool = False
    ) -> bool: ...
    async def replace_chunk_tags(
        self,
        chunk_id: UUID,
        tags: Sequence[str],
        *,
        project_context_root: Path | None,
    ) -> Chunk | None: ...

    # Access tracking
    async def increment_access(self, chunk_ids: Sequence[UUID]) -> None: ...
    async def get_access_counts(self, chunk_ids: Sequence[UUID]) -> dict[str, int]: ...

    # Cross-references
    async def add_relation(
        self, source_id: UUID, target_id: UUID, relation_type: str = "related"
    ) -> None: ...
    async def get_related(self, chunk_id: UUID) -> list[tuple[UUID, str]]: ...
    # Outgoing ``consolidated_into`` edges only: original -> summaries covering it.
    async def get_consolidation_targets(
        self, chunk_ids: Sequence[UUID]
    ) -> dict[UUID, list[UUID]]: ...
    # Incoming ``consolidated_into`` edges only: which of the ids are summaries.
    async def get_consolidation_summaries(self, chunk_ids: Sequence[UUID]) -> set[UUID]: ...
    # The originals pointing at the ids, and the re-index carry that re-links them.
    async def get_consolidation_sources(self, chunk_ids: Sequence[UUID]) -> list[UUID]: ...
    async def carry_consolidation_edges(
        self, source_ids: Sequence[UUID], target_id: UUID
    ) -> int: ...
    # Export/import: the edges inside a chunk set, and the guarded restore of them.
    async def get_relations_among(
        self, chunk_ids: Sequence[UUID]
    ) -> list[tuple[UUID, UUID, str]]: ...
    async def insert_relations(self, edges: Sequence[tuple[UUID, UUID, str]]) -> int: ...
    async def delete_relation(self, source_id: UUID, target_id: UUID) -> bool: ...
    # The current row and topology of each id a duplicate scan would list now,
    # in one statement. A hidden path's chunks are absent, as a missing id is.
    async def get_chunks_with_topology(
        self, chunk_ids: Sequence[UUID]
    ) -> dict[UUID, tuple[Chunk, ChunkTopology]]: ...

    # Share lineage (chunk_links)
    async def add_chunk_link(
        self,
        source_id: UUID | None,
        target_id: UUID,
        link_type: str,
        namespace_target: str,
    ) -> None: ...
    async def get_chunk_link(
        self, target_id: UUID, link_type: str = "shared"
    ) -> ChunkLink | None: ...
    async def get_chunks_shared_from(
        self, source_id: UUID, link_type: str | None = None
    ) -> list[ChunkLink]: ...
    async def get_chunks_shared_from_batch(
        self, source_ids: Sequence[UUID], link_type: str | None = None
    ) -> dict[UUID, list[ChunkLink]]: ...
    async def walk_share_chain(
        self,
        target_id: UUID,
        *,
        link_type: str = "shared",
        max_depth: int = 100,
    ) -> list[ChunkLink]: ...

    # Sessions (episodic memory)
    async def create_session(
        self, session_id: str, agent_id: str, namespace: str, metadata: dict | None = None
    ) -> None: ...
    async def end_session(
        self,
        session_id: str,
        summary: str | None,
        metadata: dict,
        *,
        bypasses_drain: bool = False,
    ) -> bool: ...
    async def finalize_session_summary(
        self, session_id: str, summary: str, patch: dict
    ) -> bool: ...
    async def update_session_metadata(self, session_id: str, patch: dict) -> bool: ...
    async def add_session_event(
        self,
        session_id: str,
        event_type: str,
        content: str,
        chunk_ids: list[str] | None = None,
        metadata: dict | None = None,
    ) -> None: ...
    async def list_sessions(
        self, agent_id: str | None = None, since: str | None = None, limit: int = 20
    ) -> list[dict]: ...
    async def get_session(self, session_id: str) -> dict | None: ...
    async def find_stale_active_sessions(
        self, started_before: str, *, limit: int = 100
    ) -> list[dict]: ...
    async def get_session_events(self, session_id: str) -> list[dict]: ...

    async def get_session_entities(
        self, session_id: str, *, project_context_root: Path | None
    ) -> tuple[list[dict], str | None]: ...

    # Working memory (scratchpad)
    async def scratch_set(
        self, key: str, value: str, session_id: str | None = None, expires_at: str | None = None
    ) -> None: ...
    async def scratch_get(self, key: str) -> dict | None: ...
    async def scratch_list(self, session_id: str | None = None) -> list[dict]: ...
    async def scratch_delete(self, key: str, *, expected_value: str | None = None) -> bool: ...
    async def scratch_cleanup(self, session_id: str | None = None) -> int: ...

    # Idempotency ledger (issue #1573)
    async def idempotency_get(self, tool: str, key: str) -> str | None: ...
    async def idempotency_peek(self, tool: str, key: str) -> tuple[str, str | None]: ...
    async def idempotency_claim(
        self, tool: str, key: str, ttl_s: int = 86_400
    ) -> tuple[str, str | None]: ...
    async def idempotency_complete(
        self, tool: str, key: str, result: str, ttl_s: int = 86_400
    ) -> None: ...
    async def idempotency_release(self, tool: str, key: str) -> None: ...

    # Search history
    async def save_query_history(
        self,
        query_text: str,
        query_embedding: list[float],
        result_chunk_ids: list[str],
        result_scores: list[float],
        *,
        project_context_root: Path | str | None = None,
        effective_scope: str | list[str] | tuple[str, ...] | None = None,
    ) -> None: ...
    async def get_query_history(
        self,
        limit: int = 20,
        since: str | None = None,
        *,
        project_context_root: Path | str | None = None,
    ) -> list[dict]: ...
    async def suggest_queries(
        self,
        prefix: str,
        limit: int = 5,
        *,
        project_context_root: Path | str | None = None,
    ) -> list[str]: ...

    # Explicit relevance feedback on observed search runs (#1801)
    async def save_search_feedback(
        self,
        run_id: str,
        chunk_id: str,
        judgment: str,
        *,
        replace: bool = False,
        project_context_root: Path | str | None = None,
    ) -> dict: ...
    async def get_search_feedback(
        self, run_id: str, *, project_context_root: Path | str | None = None
    ) -> list[dict]: ...
    async def get_search_run(
        self, run_id: str, *, project_context_root: Path | str | None = None
    ) -> dict: ...
    async def get_search_runs(
        self,
        limit: int = 50,
        since: str | None = None,
        *,
        project_context_root: Path | str | None = None,
    ) -> list[dict]: ...

    # Importance scoring
    async def update_importance_scores(self, scores: dict[str, float]) -> int: ...
    async def get_importance_scores(self, chunk_ids: list) -> dict[str, float]: ...

    # Entity-match boost (Stage 7b). The rest of the entity surface
    # (upsert/scan/search) is reached by duck typing from the entity tools;
    # this one is declared because the search pipeline types storage as
    # ``StorageBackend``.
    async def get_matching_entities(
        self,
        chunk_ids: list[str],
        entity_keys: list[tuple[str, str]],
        min_confidence: float = 0.0,
    ) -> dict[str, set[tuple[str, str]]]: ...
    async def get_entity_type_counts(self) -> dict[str, int]: ...

    # Analytics (replaces direct _get_db() access in tools)
    async def get_health_report(
        self,
        namespace: str | None = None,
        *,
        project_context_root: Path | None = None,
    ) -> dict: ...
    async def get_frequently_accessed(
        self,
        namespace: str | None = None,
        limit: int = 20,
        *,
        project_context_root: Path | None = None,
    ) -> list[dict]: ...
    async def get_agent_sessions(self, since: str | None = None, limit: int = 20) -> list[dict]: ...
    async def get_knowledge_gaps(
        self, limit: int = 10, *, project_context_root: Path | None = None
    ) -> list[dict]: ...
    async def get_most_connected(
        self,
        limit: int = 5,
        *,
        namespace: str | None = None,
        project_context_root: Path | None = None,
    ) -> list[dict]:
        """Most cross-referenced chunks inside the caller's boundary.

        Implementations must screen the hub and both endpoints of every
        counted edge before ranking, so ``link_count`` is the visible degree
        and ``limit`` cuts the caller's own ordering (#2244).
        """
        ...

    async def get_chunk_factors(
        self,
        namespace: str | None = None,
        *,
        project_context_root: Path | None = None,
    ) -> list[dict]: ...
    async def get_consolidation_groups(
        self, min_size: int = 3, max_groups: int = 10
    ) -> list[dict]: ...

    # Scratch promote
    async def scratch_promote(self, key: str, *, expected_value: str | None = None) -> bool: ...

    # Namespace metadata
    async def get_namespace_meta(self, namespace: str) -> dict | None: ...
    async def set_namespace_meta(
        self,
        namespace: str,
        description: str | None = None,
        color: str | None = None,
        *,
        surface: str = "storage",
    ) -> None: ...
    async def list_namespace_meta(self, *, listed: bool = False) -> list[dict]: ...
    async def assign_namespace(
        self,
        namespace: str,
        source_filter: str | None = None,
        old_namespace: str | None = None,
        *,
        merge: bool = False,
        candidates: Sequence[NamespaceChunkCandidate] | None = None,
    ) -> NamespaceAssignResult: ...
