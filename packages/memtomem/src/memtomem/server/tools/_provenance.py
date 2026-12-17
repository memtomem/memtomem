"""Write provenance: what a session actually wrote (issue #1876).

``_maybe_auto_summarize`` used to choose the chunks it summarizes by the
session row's namespace. For an unbound session the writes are not
pinned to that namespace — the indexing engine resolves it from
namespace policy rules, the parent folder, or ``default_namespace`` — so
the recall missed them and the session ended with no summary.

The fix is to stop inferring and start recording. Every chunk-creating
MCP write surface appends one ``session_events`` row naming the chunk
ids it wrote; the auto-summary reads those ids back instead of guessing
a namespace. For an append the indexer can name, those are the chunks
the append became, not every chunk the file's re-index upserted
(:func:`written_chunk_ids`).

Three properties this module exists to hold:

**Only marked events count.** ``session_events.chunk_ids`` is a general
column — the LangGraph adapter lets a caller attach *recall* result ids
to a ``"query"`` event. Reading writes off the bare presence of
``chunk_ids`` would summarize what the session read. Consumers must
filter on ``metadata["provenance"] == PROVENANCE_KIND``, never on the
column being non-empty.

**One event per write call.** An earlier draft sharded large id lists
across several events. That turns ``event_counts`` from a count of
logical writes into a count of pages — one ``mem_index`` showing up as
twenty ``index`` events — and that number is rendered by
``mem_session_end``, stored in the session metadata, written into the
archive frontmatter, and reported by ``mm session show``, the web totals
and ``langgraph.end_agent_session``. Keeping it 1:1 leaves all six
consumers untouched.

**A short list says so.** The session row carries a marker meaning
"this session records provenance" — *not* "this provenance is
complete". Completeness is decided by ``provenance_incomplete`` alone,
which is set on truncation, on a failed event write, when the write
outran session teardown, by the mutation surfaces below, and by any end
that could not account for every write (#3895): an end from another
process, an end while an untracked mutation is still running, and an end
after a flag write that failed. A consumer that trusts the marker without
checking the flag will present a partial input set as the whole story.

``mem_edit`` and ``mem_delete`` record no event and instead set the flag
unconditionally. They do produce ``new_chunk_ids``, but an edit
re-chunks the file: those ids are replacements, not additions, and
feeding them to a summary would describe a rewrite as new material —
while the ids an earlier write recorded for the same file have just gone
dangling. Silently skipping them is the one thing that is not allowed:
an edit-only session would then carry the marker, report zero writes,
and offer no dangling id for the consumer to notice, so "wrote nothing"
would read as fact.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

# Defined in ``memtomem.constants`` — non-server writers (the CLI's
# ``mm session end``, the in-process LangGraph adapter) stamp them too.
# Re-exported here so this module's import path stays valid.
from memtomem.constants import (
    SUMMARY_PROVENANCE_EXACT as SUMMARY_PROVENANCE_EXACT,
    SUMMARY_PROVENANCE_FALLBACK as SUMMARY_PROVENANCE_FALLBACK,
    SUMMARY_PROVENANCE_MANUAL as SUMMARY_PROVENANCE_MANUAL,
)
from memtomem.server.tools.multi_agent import _resolve_agent_namespace
from memtomem.session_provenance import PROVENANCE_KIND as PROVENANCE_KIND
from memtomem.session_provenance import context_digest

if TYPE_CHECKING:
    from memtomem.models import IndexingStats
    from memtomem.server.context import AppContext

logger = logging.getLogger(__name__)

# Cap on ids carried by a single event. ``chunk_ids`` is TEXT, so 10k
# UUID strings (~370 KB) fits without a row-size problem, and a write
# that large already trips the summary's own input-size gate. The cost
# is on the read side — ``get_session_events`` re-parses every row on
# each session teardown — which is why this is a cap and not a target.
# Lowering it is not free: past the cap a session is marked incomplete,
# and a consumer treats an incomplete session more conservatively.
MAX_IDS_PER_EVENT = 10_000


def render_event_content(event_type: str, chunk_count: int, *, truncated: bool) -> str:
    """Build the event's ``content``: a fixed descriptor, never prose.

    ``formation.scan_session_candidates`` regex-classifies *every*
    session event's ``content`` into review candidates and copies it
    verbatim into both the candidate body and its proposed diff, and the
    web API renders it. So this string must never carry the note body, a
    filesystem path, or a URL, and its vocabulary must not collide with
    the classifier's patterns. ``test_write_provenance`` pins that for
    every event type rather than leaving it to inspection.
    """
    base = f"{PROVENANCE_KIND} {event_type} chunks={chunk_count}"
    return f"{base} truncated={MAX_IDS_PER_EVENT}" if truncated else base


async def capture_session_and_namespace_split(
    app: AppContext, namespace: str | None
) -> tuple[str | None, str | None, str | None]:
    """Read the active session id and resolve the namespace as one unit.

    Both reads have to happen under a single ``_session_lock``
    acquisition. ``_resolve_agent_namespace`` is synchronous and takes no
    lock of its own, so splitting them lets a session transition land
    between the two: the chunks would be written under the new session's
    namespace and attributed to the old session's provenance, which is
    the same class of mismatch #1876 is about.

    Call this at the point the namespace is resolved — for the CRUD
    surfaces that is *inside* the file lock, deliberately: waiting on the
    lock is a suspension point, and the write must be attributed to the
    session live when it actually happened, not the one live when the
    tool was invoked.

    A session claimed by ``mem_session_end`` / a superseding start is
    already sealed for new provenance even though its public handle stays
    set until teardown finishes. The handle is still needed to preserve
    agent-namespace routing, but assigning a new write to the closing
    session after its drain boundary would let the write miss the event
    snapshot and invalidate an archive summary that is already being
    generated. Claim and capture use this same lock, so a write either
    captured the session before the claim (and its earlier gauge ticket is
    covered by the drain) or is excluded from the closing session here.

    Returns the caller's namespace and the session-derived one *separately*
    so a caller can tell which it got (#2104). ``mem_index`` needs the
    distinction: a namespace the caller named is intent for this call and may
    move existing rows, while a namespace inherited from an agent session is
    ambient context and must bind only sources the store has never seen.
    Collapsing the two is what let ``mem_index(force=true)`` under a session
    restamp every file it re-embedded. Callers that write genuinely new
    content (``mem_add``, ``mem_batch_add``, ``mem_fetch``) want the collapsed
    form and use :func:`capture_session_and_namespace`.

    An empty ``namespace`` is normalized to ``None`` — the collapsed form has
    always treated ``""`` as absent via its ``or``, and handing a raw ``""``
    to the indexer as an explicit namespace would stamp rows with it.
    """
    async with app._session_lock:
        session_id = app.current_session_id
        if session_id in app._ending_session_ids:
            session_id = None
        resolved = _resolve_agent_namespace(app, None)
    return session_id, (namespace or None), resolved


async def capture_session_and_namespace(
    app: AppContext, namespace: str | None
) -> tuple[str | None, str | None]:
    """Session id plus the one namespace a write should use.

    The collapsed form of :func:`capture_session_and_namespace_split` for the
    surfaces that write new content and want the caller's namespace to fall
    back to the session's (#2004). See the split form for why ``mem_index``
    needs the two kept apart.
    """
    session_id, caller_ns, session_ns = await capture_session_and_namespace_split(app, namespace)
    return session_id, (caller_ns or session_ns)


async def mark_provenance_incomplete(app: AppContext, session_id: str | None) -> None:
    """Record that this session's provenance is not the whole story.

    Best effort and never raises: it runs alongside a memory write that
    has already landed on disk and in the index, and bookkeeping must not
    fail it. The ERROR level is deliberate and distinct — this is the one
    state where a consumer can be actively *wrong* rather than merely
    conservative, because the session still claims to record provenance
    while nothing says the record is short.

    A write that fails — the writer connection is owned by another task, say —
    leaves the session in ``_provenance_flag_pending``, which this process's
    own teardown folds into the ending row (:func:`provenance_gap_at_end`).
    Swallowing the failure alone would let that end report the session
    complete. Only while such a teardown can still come: the session is the
    open one, or its end is in progress. Past that, the ending row already
    accounts for this write — a mutation still running was registered, and a
    tracked write was drained or the drain timed out — and a bit kept for a
    session no end will read would stay for the life of the process.
    """
    if session_id is None:
        return
    try:
        await app.storage.update_session_metadata(session_id, {"provenance_incomplete": True})
    except Exception:
        if session_id == app.current_session_id or session_id in app._ending_session_ids:
            app._provenance_flag_pending.add(session_id)
        logger.error("provenance_flag_write_failed session_id=%s", session_id, exc_info=True)


def provenance_gap_at_end(app: AppContext, session_id: str) -> bool:
    """Whether the session's ending row must carry ``provenance_incomplete``.

    True while an untracked mutation that captured the session is still
    running (:func:`untracked_write`), or when a flag write for it failed.
    Read by the owning teardowns right before their end write, with no await
    in between, so an untracked mutation is either still registered here or
    has already landed its flag (or its pending bit) before the read.
    """
    return session_id in app._provenance_flag_pending or bool(
        app._untracked_in_flight.get(session_id)
    )


def drop_pending_flag(app: AppContext, session_id: str) -> None:
    """Forget a session's pending flag once no end of it can still read it.

    Called after an end write returned, and when a teardown releases its claim
    with the session no longer open. Never after a failed end that leaves the
    session open: the next end must still see the bit.
    """
    app._provenance_flag_pending.discard(session_id)


def written_chunk_ids(stats: IndexingStats) -> tuple[Any, ...]:
    """The chunk ids a write's provenance event names.

    ``new_chunk_ids`` covers the whole file's re-index. For an append it
    holds a pending edit's chunks, and it misses the append's own chunk
    when that chunk kept an existing id by content hash, which leaves the
    write with no event at all. When the indexer attributed the append
    (``exact`` or ``merged``, #3292) its ``appended_chunk_ids`` are the
    chunks the append became, so those are recorded instead (#3315).
    ``merged`` chunks also hold earlier text; :func:`_flag_imprecise_write`
    in ``memory_crud`` marks the session for that, so the ids only have
    to be the right chunks, not chunks of this write's text alone.

    Everything else keeps ``new_chunk_ids``: ``unverified`` (the default
    for every caller that does not pass ``append_region``, and for an
    append the indexer could not attribute), and any stats object without
    the field.
    """
    if getattr(stats, "appended_attribution", "unverified") != "unverified":
        return tuple(getattr(stats, "appended_chunk_ids", ()) or ())
    return tuple(getattr(stats, "new_chunk_ids", ()) or ())


async def record_write_provenance(
    app: AppContext,
    *,
    session_id: str | None,
    event_type: str,
    stats: IndexingStats | None,
) -> None:
    """Append one provenance event naming the chunks this write produced,
    as :func:`written_chunk_ids` selects them.

    ``session_id`` is passed in, never read from ``app`` here: the caller
    captured it at write time via :func:`capture_session_and_namespace`,
    and re-reading it now would undo that.

    Never raises. A failed event write is logged and downgraded to
    :func:`mark_provenance_incomplete` — a consumer that sees the flag
    falls back instead of trusting a short list.
    """
    if session_id is None:
        return
    if stats is None:
        return
    ids = written_chunk_ids(stats)
    if not ids:
        return

    chunk_count = len(ids)
    truncated = chunk_count > MAX_IDS_PER_EVENT
    # The stats hold UUIDs; ``add_session_event`` hands the list straight
    # to ``json.dumps``, which cannot serialize them. ``chunk_count`` stays
    # the *true* count so a consumer knows how much a truncated event lost.
    recorded = [str(cid) for cid in (ids[:MAX_IDS_PER_EVENT] if truncated else ids)]
    metadata: dict[str, Any] = {"provenance": PROVENANCE_KIND, "chunk_count": chunk_count}
    if truncated:
        metadata["truncated"] = True

    try:
        if not truncated and (contexts := getattr(stats, "write_contexts", ())):
            by_id = dict(contexts)
            metadata["context_sha256"] = context_digest(by_id[cid] for cid in ids)
        await app.storage.add_session_event(
            session_id,
            event_type,
            render_event_content(event_type, chunk_count, truncated=truncated),
            recorded,
            metadata,
        )
    except Exception:
        logger.warning(
            "provenance_event_write_failed session_id=%s event_type=%s",
            session_id,
            event_type,
            exc_info=True,
        )
        await mark_provenance_incomplete(app, session_id)
        return

    # Did a write that captured this session before the seal outrun it? Its
    # gauge ticket is inside the drain boundary, but a timeout can still let
    # the event land after teardown's snapshot. Checked *after* the write, so
    # a claim taken while the write was in flight is still seen.
    async with app._session_lock:
        sealed = session_id in app._ending_session_ids or app.current_session_id != session_id

    if truncated or sealed:
        await mark_provenance_incomplete(app, session_id)


@contextlib.asynccontextmanager
async def untracked_write(app: AppContext, *, admit: bool = True) -> AsyncIterator[str | None]:
    """Span an operation that changes the session's inputs without recording
    them, yielding the session it belongs to.

    The session is read *before* the operation's awaits, not after: reading
    afterwards would let a session that ended meanwhile lose the flag
    entirely, or a session that started meanwhile inherit the previous one's
    mutation.

    As with tracked writes, a claimed session is sealed. A mutation that
    reaches this point after teardown claimed the session belongs outside
    that session's historical input set and is attributed to no session.

    The captured session is registered in ``_untracked_in_flight`` for the
    whole span, in the same ``_session_lock`` acquisition as the read, and
    so before any claim of it. An end of that session in this process reads
    the registration right before its end write
    (:func:`provenance_gap_at_end`): an operation still running then is one
    whose flag would land after ``ended_at``, so the end sets the flag
    itself (#3895). Nothing waits. A long import would outlast any drain
    budget, and a drain waits on every earlier write, so admitting these
    operations to it would time out — and flag — sessions they never
    captured.

    An exception or cancellation out of the span flags the captured session
    before it is unregistered: the operation may have committed part of its
    work before failing. A refusal raised before anything was written is
    flagged too — conservative, never wrong.

    ``admit=False`` is for a call that cannot invalidate a chunk id an event
    records — a dry run, or ``mem_ns_assign`` without ``merge``, which moves
    chunks but keeps their ids. It yields ``None``, registers nothing and
    flags nothing.
    """
    if not admit:
        yield None
        return
    async with app._session_lock:
        session_id = app.current_session_id
        if session_id in app._ending_session_ids:
            session_id = None
        if session_id is not None:
            app._untracked_in_flight[session_id] = app._untracked_in_flight.get(session_id, 0) + 1
    try:
        yield session_id
    except (Exception, asyncio.CancelledError):
        await mark_provenance_incomplete(app, session_id)
        raise
    finally:
        # Synchronous on purpose: no await, so a second cancellation cannot
        # skip it and leave the session counted as busy forever.
        if session_id is not None:
            remaining = app._untracked_in_flight.get(session_id, 0) - 1
            if remaining > 0:
                app._untracked_in_flight[session_id] = remaining
            else:
                app._untracked_in_flight.pop(session_id, None)


async def flag_untracked_write(app: AppContext, session_id: str | None) -> None:
    """Tell a session its provenance does not describe everything that
    happened inside it.

    Used by the surfaces that change a session's chunk set without
    recording a provenance event: ``mem_edit`` and ``mem_delete``, whose
    ``new_chunk_ids`` are re-chunk artifacts rather than new material
    (summarizing them would describe a rewrite as something newly
    written, while the ids an earlier write recorded for the same file
    have just gone dangling); the bulk delete branches, which remove
    chunks an earlier event still names; and the bulk importers, whose
    output is an ingest rather than session work.

    Staying silent is the one option not available for any of them. The
    session would carry the provenance marker, report only the writes
    that *were* tracked, and leave nothing for a consumer to trip over —
    so a partial record would read as a complete one. The flag makes the
    gap visible without pretending to describe it.

    Call it inside the :func:`untracked_write` span that captured
    ``session_id``. The span, not this call, is what keeps an end of the
    session from being observed unflagged while the operation runs.
    """
    await mark_provenance_incomplete(app, session_id)
