"""Review-first memory formation actions."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from memtomem._settlement import settle_async_outcome
from memtomem.formation import (
    DEFAULT_STALE_CLAIM_MINUTES,
    candidate_neighbour_evidence,
    propose_memory_candidate,
    scan_session_candidates,
)
from memtomem.pinned import PinnedContextStore
from memtomem.generation import hold_app_generation
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register


logger = logging.getLogger(__name__)


class _CandidateClaimLost(Exception):
    """The candidate left the pending queue before this approval could write."""


@mcp.tool()
@tool_handler
@register("formation")
async def mem_formation_scan(session_id: str, ctx: CtxType = None) -> str:
    """Generate review candidates from one exact session's events; writes no long-term memory.

    Classifies the session's recorded events and queues the ones that look
    memory-worthy as ``pending`` candidates. Events that carry a privacy hit
    are skipped rather than queued. Approval is a separate step
    (``mem_candidate_review``) — nothing durable is written here.

    Args:
        session_id: Session whose events to scan. Only this session's events
            are considered; there is no "scan everything" mode.
    """
    app = await _get_app_initialized(ctx)
    candidates = await scan_session_candidates(app.storage, session_id)
    return json.dumps({"created": len(candidates), "candidates": candidates}, ensure_ascii=False)


@mcp.tool()
@tool_handler
@register("formation")
async def mem_candidate_propose(
    content: str,
    source: str,
    source_ref: str,
    idempotency_key: str,
    ctx: CtxType = None,
) -> str:
    """Queue an explicit pending candidate; never write durable memory.

    For an external agent that already knows what it wants remembered. The
    proposal is queued for review, never promoted here.

    Args:
        content: Candidate text (max 2,000 chars, non-empty). Rejected
            outright if it matches a privacy pattern — there is no
            force_unsafe valve on this path.
        source: Short origin identifier for the proposal — required,
            non-whitespace, max 128 chars.
        source_ref: Pointer back to the origin — URL, file path, message id
            (max 512 chars). Also privacy-scanned.
        idempotency_key: Caller-chosen key — required, non-whitespace, max
            256 chars — that makes a retry safe: a repeat with the SAME
            content returns the original candidate with ``duplicate: true``
            instead of queueing a second one. Reusing the key with
            different content is an error, not a second candidate.
    """
    app = await _get_app_initialized(ctx)
    candidate, duplicate = await propose_memory_candidate(
        app.storage,
        content,
        source=source,
        source_ref=source_ref,
        idempotency_key=idempotency_key,
    )
    return json.dumps(
        {
            "ok": True,
            "candidate_id": candidate["id"],
            "status": candidate["status"],
            "created_at": candidate["created_at"],
            "duplicate": duplicate,
        },
        ensure_ascii=False,
    )


@mcp.tool()
@tool_handler
@register("formation")
async def mem_candidate_list(status: str = "pending", limit: int = 100, ctx: CtxType = None) -> str:
    """List memory-formation review candidates.

    Expired ``pending`` candidates are flipped to ``expired`` as a side effect
    of listing, so the pending queue is always current.

    Args:
        status: Status to list — ``pending`` (default), ``approved``,
            ``rejected``, ``expired``, ``writing``, or ``write_uncertain``.
            An unknown status is not an error; it returns an empty list.
        limit: Maximum candidates to return, oldest first (default 100).
    """
    app = await _get_app_initialized(ctx)
    return json.dumps(
        await app.storage.list_memory_candidates(status=status, limit=limit),
        ensure_ascii=False,
    )


@mcp.tool()
@tool_handler
@register("formation")
async def mem_candidate_evidence(candidate_id: str, top_k: int = 5, ctx: CtxType = None) -> str:
    """Show what stored memory already says about one pending candidate.

    Advisory: it decides nothing and writes no memory. (Like every candidate
    lookup, fetching one can flip an *already-expired* pending candidate to
    ``expired`` — a pre-existing property of the accessor, not of this action.)
    Returns the nearest existing
    memories with a dense score, a token-overlap ratio, and a label —
    ``restatement_candidate`` (the store may already say this),
    ``potential_conflict`` (same topic, different words — could equally be a
    paraphrase), or ``related``. A high score is not proof of either; read the
    excerpts.

    The comparison corpus is the indexed memories in the caller's scope. Other
    pending candidates are not compared against each other, and pinned-context
    blocks are not visible to it.

    ``status`` reports whether the lookup ran: ``available`` (an empty
    ``neighbours`` then means nothing is close), ``dense_disabled`` (bm25-only
    store — no signal exists), ``dense_not_indexed`` (chunks exist but none
    carry a vector yet), ``dimension_mismatch``, or ``unavailable``. When the
    store can answer, ``coverage`` gives ``{"total", "with_dense"}`` for the
    same scope, so a thin result set from a partly-indexed corpus is not read
    as an empty store. Evidence never blocks review; a failed lookup is
    reported, not raised.

    Args:
        candidate_id: Candidate to gather evidence for, in any status.
        top_k: Maximum neighbours to return, 1-20 (default 5). Out-of-range
            values return an error, not a clamp.
    """
    if not 1 <= top_k <= 20:
        return json.dumps({"ok": False, "reason": "top_k must be between 1 and 20"})
    app = await _get_app_initialized(ctx)
    candidate = await app.storage.get_memory_candidate(candidate_id)
    if candidate is None:
        return json.dumps({"ok": False, "reason": "candidate not found"})

    from memtomem.server.formatters import _display_path
    from memtomem.server.tools.search import _resolve_project_context_root

    # Reaches the embedder, so it counts into the generation (#2180/#2199).
    with hold_app_generation(app):
        evidence = await candidate_neighbour_evidence(
            app.storage,
            app.embedder,
            candidate,
            top_k=top_k,
            project_context_root=_resolve_project_context_root(app),
            # Same path formatter mem_search results go through, so this surface
            # discloses no more than the existing MCP read surface does.
            display_path=_display_path,
        )
    return json.dumps({"ok": True, **evidence}, ensure_ascii=False)


@mcp.tool()
@tool_handler
@register("formation")
async def mem_candidate_recover(
    stale_after_minutes: int = DEFAULT_STALE_CLAIM_MINUTES,
    limit: int = 100,
    actor: str = "mcp-operator",
    ctx: CtxType = None,
) -> str:
    """Return stale interrupted approval claims to the pending queue.

    An approval claims its candidate before writing; a crash between claim and
    finalize leaves it stuck. This releases claims older than the cutoff back
    to ``pending`` so they can be reviewed again.

    Args:
        stale_after_minutes: Age a claim must exceed to be released, 1-1440
            (default 15). Out-of-range values return an error, not a clamp.
        limit: Maximum claims to release in one call, 1-1000 (default 100).
        actor: Non-empty identifier recorded on each release for the audit
            trail (default "mcp-operator").
    """
    if not 1 <= stale_after_minutes <= 1440:
        return json.dumps({"ok": False, "reason": "stale_after_minutes must be between 1 and 1440"})
    if not 1 <= limit <= 1000:
        return json.dumps({"ok": False, "reason": "limit must be between 1 and 1000"})
    if not actor.strip():
        return json.dumps({"ok": False, "reason": "actor cannot be empty"})
    app = await _get_app_initialized(ctx)
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=stale_after_minutes)
    recovered = await app.storage.recover_stale_memory_candidates(
        stale_before=stale_before.isoformat(timespec="seconds"),
        actor=actor,
        limit=limit,
    )
    return json.dumps(
        {
            "ok": True,
            "recovered": len(recovered),
            "candidate_ids": recovered,
            "stale_before": stale_before.isoformat(timespec="seconds"),
        }
    )


@mcp.tool()
@tool_handler
@register("formation")
async def mem_candidate_review(
    candidate_id: str,
    decision: str,
    reviewer: str = "user",
    reason: str = "",
    ctx: CtxType = None,
) -> str:
    """Approve or reject a candidate; only approval writes durable memory.

    Approval claims the candidate, performs the durable write (a pinned block
    or a ``mem_add``, per the candidate's destination), then finalizes. If the
    claim is recovered concurrently after the write landed, the candidate is
    quarantined as ``write_uncertain`` and the response says the write already
    persisted — inspect it rather than re-approving.

    Args:
        candidate_id: Candidate to decide on.
        decision: ``approve`` or ``reject``; anything else is refused.
        reviewer: Who decided, recorded on the candidate (default "user").
        reason: Free-text justification. Required — along with a non-empty
            reviewer — when rejecting a ``write_uncertain`` candidate, since
            that resolution asserts the durable destination was inspected.
    """
    app = await _get_app_initialized(ctx)
    if not reviewer.strip():
        return json.dumps({"ok": False, "reason": "reviewer cannot be empty"})
    candidate = await app.storage.get_memory_candidate(candidate_id)
    if candidate is None:
        return json.dumps({"ok": False, "reason": "candidate not found"})
    if decision == "reject":
        if candidate["status"] == "write_uncertain":
            if not reviewer.strip():
                return json.dumps({"ok": False, "reason": "reviewer cannot be empty"})
            if not reason.strip():
                return json.dumps(
                    {
                        "ok": False,
                        "reason": (
                            "resolving write_uncertain requires a reason after "
                            "inspecting the durable destination"
                        ),
                    }
                )
            changed = await app.storage.resolve_uncertain_memory_candidate(
                candidate_id, reviewer=reviewer, reason=reason
            )
            if changed and (clear := getattr(app, "clear_candidate_uncertain", None)) is not None:
                clear(candidate_id)
            return json.dumps(
                {
                    "ok": changed,
                    "status": "rejected" if changed else "state_changed",
                    "resolved_from": "write_uncertain",
                }
            )
        if candidate["status"] != "pending":
            return json.dumps(
                {"ok": False, "reason": f"candidate not pending ({candidate['status']})"}
            )
        changed = await app.storage.decide_memory_candidate(
            candidate_id, "rejected", reviewer, reason
        )
        if changed and (clear := getattr(app, "clear_candidate_uncertain", None)) is not None:
            clear(candidate_id)
        return json.dumps({"ok": changed, "status": "rejected"})
    if decision != "approve":
        return json.dumps({"ok": False, "reason": "decision must be approve or reject"})
    if (is_uncertain := getattr(app, "is_candidate_uncertain", None)) is not None and is_uncertain(
        candidate_id
    ):
        return json.dumps(
            {
                "ok": False,
                "reason": (
                    "candidate write is uncertain because quarantine failed while the "
                    "database writer stayed busy; inspect the memory file and reject it "
                    "rather than re-approving"
                ),
            }
        )
    if candidate["status"] != "pending":
        return json.dumps({"ok": False, "reason": f"candidate not pending ({candidate['status']})"})

    from memtomem.indexing.engine import PrivacyRejection
    from memtomem.server.tools.memory_crud import TimedOutAfterAppendError

    claimed = False
    appended: list[str] = []

    async def claim_before_write() -> None:
        nonlocal claimed
        if await app.storage.claim_memory_candidate(candidate_id, reviewer, reason) is None:
            raise _CandidateClaimLost
        claimed = True

    async def release_if_claimed() -> asyncio.CancelledError | None:
        if not claimed:
            return None
        outcome = await settle_async_outcome(
            f"release memory candidate {candidate_id}",
            app.storage.release_memory_candidate(candidate_id),
        )
        if not outcome.ok:
            logger.warning("could not release candidate %s", candidate_id, exc_info=outcome.error)
        return outcome.cancelled

    async def quarantine_write_uncertain(
        *, reason: str
    ) -> tuple[bool | None, asyncio.CancelledError | None]:
        # Stale-claim recovery may already have moved the claim back to
        # ``pending`` while the append ran; quarantine it from there too, or a
        # re-approval would append it a second time.
        async def _quarantine() -> bool:
            return bool(
                await app.storage.mark_claimed_candidate_write_uncertain(
                    candidate_id, actor="mcp-approve", reason=reason
                )
                or await app.storage.mark_memory_candidate_write_uncertain(
                    candidate_id, actor="mcp-approve", reason=reason
                )
            )

        outcome = await settle_async_outcome(
            f"quarantine memory candidate {candidate_id}",
            _quarantine(),
        )
        if not outcome.ok:
            logger.warning(
                "could not quarantine candidate %s", candidate_id, exc_info=outcome.error
            )
            if (mark := getattr(app, "mark_candidate_uncertain", None)) is not None:
                mark(candidate_id)
            return None, outcome.cancelled
        return bool(outcome.value), outcome.cancelled

    try:
        if candidate["destination"] == "pinned":
            from memtomem.server.tools.search import _resolve_project_context_root

            await claim_before_write()
            store = PinnedContextStore(app.config, project_root=_resolve_project_context_root(app))
            block = store.set(
                f"candidate-{candidate_id[:8]}",
                candidate["content"],
                description=f"Approved {candidate['kind']} candidate",
            )
            write_result: object = block.as_dict()
        else:
            from memtomem.server.tools.memory_crud import _mem_add_core

            message, stats = await _mem_add_core(
                content=candidate["content"],
                title=f"Approved {candidate['kind']}",
                tags=["formation-approved", candidate["kind"]],
                file=None,
                namespace=None,
                template=None,
                ctx=ctx,
                event_type="candidate_review",
                before_append=claim_before_write,
                on_appended=appended.append,
            )
            if stats is None:
                cancel = await release_if_claimed()
                if cancel is not None:
                    raise cancel
                return json.dumps({"ok": False, "reason": message}, ensure_ascii=False)
            write_result = {
                "message": message,
                "new_chunk_ids": [str(chunk_id) for chunk_id in stats.new_chunk_ids],
            }
    except _CandidateClaimLost:
        return json.dumps({"ok": False, "reason": "candidate state changed concurrently"})
    except (PrivacyRejection, TimedOutAfterAppendError) as exc:
        if isinstance(exc, PrivacyRejection):
            if exc.mutation_outcome != "appended":
                cancel = await release_if_claimed()
                if cancel is not None:
                    raise cancel
                raise
            # The candidate is in the file but its result may not be indexed.
            # Releasing the claim would let a re-approval append it again.
            detail = exc.mutation_detail("approve", outcome="appended", surface="mcp")
            # The stored reason is read back by ``mm review`` as well as here, so it
            # names no surface's command.
            reason = exc.mutation_detail("approve", outcome="appended", surface="neutral")
        else:
            # A timeout after the append (#3621): in the file just the same, so
            # the same quarantine. Its text names no command either.
            detail = reason = exc.detail("approve")
        # A quarantine that cannot be recorded must not fall through to the
        # release below: the append is durable either way.
        quarantined, cancel = await quarantine_write_uncertain(reason=reason)
        if cancel is not None:
            raise cancel
        if quarantined is None:
            status = "quarantine_failed"
            detail += " The candidate could not be quarantined; do not re-approve it."
        else:
            status = "write_uncertain" if quarantined else "state_changed"
        return json.dumps(
            {
                "ok": False,
                "status": status,
                "durable_write_persisted": True,
                "reason": detail,
            },
            ensure_ascii=False,
        )
    except (Exception, asyncio.CancelledError) as exc:
        if appended:
            quarantine_reason = (
                "Durable write landed before approval was cancelled; "
                "inspect the memory file and do not re-approve this candidate."
                if isinstance(exc, asyncio.CancelledError)
                else (
                    f"Durable write landed before approval failed ({type(exc).__name__}); "
                    "inspect the memory file and do not re-approve this candidate."
                )
            )
            await quarantine_write_uncertain(reason=quarantine_reason)
        else:
            await release_if_claimed()
        raise
    finalize_outcome = await settle_async_outcome(
        f"finalize memory candidate {candidate_id}",
        app.storage.finalize_memory_candidate(candidate_id),
    )
    if not finalize_outcome.ok:
        logger.warning(
            "could not finalize candidate %s", candidate_id, exc_info=finalize_outcome.error
        )
        if (mark := getattr(app, "mark_candidate_uncertain", None)) is not None:
            mark(candidate_id)
        if finalize_outcome.cancelled is not None:
            raise finalize_outcome.cancelled
        return json.dumps(
            {
                "ok": False,
                "status": "finalize_failed",
                "durable_write_persisted": True,
                "reason": (
                    "Durable write completed, but the approval claim could not be finalized "
                    "because the database writer stayed busy; inspect the memory file and "
                    "do not re-approve this candidate."
                ),
                "write": write_result,
            },
            ensure_ascii=False,
        )
    if finalize_outcome.cancelled is not None:
        raise finalize_outcome.cancelled
    changed = bool(finalize_outcome.value)
    if not changed:
        warning = (
            "Durable write completed, but the approval claim was recovered concurrently. "
            "The write already persists; inspect the returned write details before taking "
            "further action and do not re-approve this candidate."
        )
        recovered_outcome = await settle_async_outcome(
            f"quarantine recovered candidate {candidate_id}",
            app.storage.mark_memory_candidate_write_uncertain(
                candidate_id, actor="mcp-finalizer", reason=warning
            ),
        )
        if recovered_outcome.cancelled is not None:
            raise recovered_outcome.cancelled
        quarantined_recovered = bool(recovered_outcome.value) if recovered_outcome.ok else False
        return json.dumps(
            {
                "ok": False,
                "status": "write_uncertain" if quarantined_recovered else "state_changed",
                "durable_write_persisted": True,
                "reason": warning,
                "write": write_result,
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {"ok": True, "status": "approved", "write": write_result},
        ensure_ascii=False,
    )
