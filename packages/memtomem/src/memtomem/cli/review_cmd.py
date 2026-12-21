"""CLI review queue for candidate memories."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click

from memtomem._settlement import settle_async_outcome, settle_thread_write
from memtomem.formation import DEFAULT_STALE_CLAIM_MINUTES

logger = logging.getLogger(__name__)


@click.group("review")
def review() -> None:
    """Generate and adjudicate review-first memory candidates."""


@review.command("scan")
@click.argument("session_id")
def scan(session_id: str) -> None:
    """Generate candidates from one exact session."""
    asyncio.run(_scan(session_id))


async def _scan(session_id: str) -> None:
    from memtomem.cli._bootstrap import cli_components
    from memtomem.formation import scan_session_candidates

    async with cli_components() as comp:
        candidates = await scan_session_candidates(comp.storage, session_id)
        click.echo(
            json.dumps({"created": len(candidates), "candidates": candidates}, ensure_ascii=False)
        )


@review.command("list")
@click.option(
    "--status",
    default="pending",
    help="Status to list: pending (default), approved, rejected, expired, writing, or write_uncertain. An unknown status lists nothing.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1, max=1000),
    default=100,
    help="Maximum candidates to return, oldest first.",
)
def list_candidates(status: str, limit: int) -> None:
    """List candidates by state."""
    asyncio.run(_list_candidates(status, limit))


async def _list_candidates(status: str, limit: int) -> None:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        click.echo(
            json.dumps(
                await comp.storage.list_memory_candidates(status=status, limit=limit),
                ensure_ascii=False,
            )
        )


@review.command("show")
@click.argument("candidate_id")
def show(candidate_id: str) -> None:
    """Show one candidate and its source evidence (not its neighbours)."""
    asyncio.run(_show(candidate_id))


async def _show(candidate_id: str) -> None:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        candidate = await comp.storage.get_memory_candidate(candidate_id)
        if candidate is None:
            raise click.ClickException("Candidate not found")
        click.echo(json.dumps(candidate, ensure_ascii=False, indent=2))


@review.command("evidence")
@click.argument("candidate_id")
@click.option(
    "--top-k",
    type=click.IntRange(min=1, max=20),
    default=5,
    help="Maximum existing memories to show.",
)
def evidence(candidate_id: str, top_k: int) -> None:
    """Show what stored memory already says about a candidate."""
    asyncio.run(_evidence(candidate_id, top_k))


async def _evidence(candidate_id: str, top_k: int) -> None:
    from memtomem.cli._bootstrap import cli_components
    from memtomem.formation import candidate_neighbour_evidence
    from memtomem.runtime.project_context import _resolve_project_context_root

    async with cli_components() as comp:
        candidate = await comp.storage.get_memory_candidate(candidate_id)
        if candidate is None:
            raise click.ClickException("Candidate not found")
        # Same project scope the MCP tool pins to (ADR-0011 PR-D): without it
        # this would sample only user-tier memories inside a registered
        # project and call the project's own memories absent.
        envelope = await candidate_neighbour_evidence(
            comp.storage,
            comp.embedder,
            candidate,
            top_k=top_k,
            project_context_root=_resolve_project_context_root(comp),
            # Paths verbatim: the CLI runs on the machine that owns them.
        )
        click.echo(json.dumps(envelope, ensure_ascii=False, indent=2))


@review.command("recover")
@click.option(
    "--stale-after-minutes",
    type=click.IntRange(min=1, max=1440),
    default=DEFAULT_STALE_CLAIM_MINUTES,
    show_default=True,
    help="Release claims older than this many minutes.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1, max=1000),
    default=100,
    help="Maximum claims to release in one run.",
)
@click.option(
    "--actor",
    default="cli-operator",
    help="Name recorded on each release in the audit trail.",
)
def recover(stale_after_minutes: int, limit: int, actor: str) -> None:
    """Return stale interrupted approval claims to the pending queue."""
    asyncio.run(_recover(stale_after_minutes, limit, actor))


async def _recover(stale_after_minutes: int, limit: int, actor: str) -> None:
    from memtomem.cli._bootstrap import cli_components

    if not actor.strip():
        raise click.ClickException("Recovery actor cannot be empty")
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=stale_after_minutes)
    async with cli_components() as comp:
        recovered = await comp.storage.recover_stale_memory_candidates(
            stale_before=stale_before.isoformat(timespec="seconds"),
            actor=actor,
            limit=limit,
        )
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "recovered": len(recovered),
                    "candidate_ids": recovered,
                    "stale_before": stale_before.isoformat(timespec="seconds"),
                }
            )
        )


async def _decide(candidate_id: str, decision: str, reviewer: str, reason: str) -> None:
    from memtomem.cli._bootstrap import cli_components
    from memtomem.indexing.engine import PrivacyRejection
    from memtomem.pinned import PinnedContextStore
    from memtomem.server.tools.search import _resolve_project_context_root
    from memtomem.tools.memory_mutation import append_warning, refuse_changed_append
    from memtomem.source_provenance import AppendRefusedError
    from memtomem.tools.memory_writer import SourceChangedError, append_entry

    reviewer = reviewer.strip()
    if not reviewer:
        raise click.ClickException("Reviewer cannot be empty")
    async with cli_components() as comp:
        candidate = await comp.storage.get_memory_candidate(candidate_id)
        if candidate is None:
            raise click.ClickException("Candidate not found")
        if decision == "rejected" and candidate["status"] == "write_uncertain":
            if not reviewer.strip():
                raise click.ClickException("Resolution reviewer cannot be empty")
            if not reason.strip():
                raise click.ClickException(
                    "Resolving write_uncertain requires --reason after inspecting "
                    "the durable destination"
                )
            changed = await comp.storage.resolve_uncertain_memory_candidate(
                candidate_id, reviewer=reviewer, reason=reason
            )
            if not changed:
                raise click.ClickException("Candidate state changed concurrently")
            click.echo(
                json.dumps(
                    {
                        "ok": True,
                        "status": "rejected",
                        "resolved_from": "write_uncertain",
                    }
                )
            )
            return
        if candidate["status"] != "pending":
            raise click.ClickException(f"Candidate is not pending (status={candidate['status']})")
        if decision == "approved":
            from memtomem import privacy
            from memtomem.tools.memory_writer import (
                entry_guard_text,
                entry_open_fence,
                open_fence_refusal,
            )

            # A daily-file entry that leaves a fence open makes every later entry
            # in that file code inside it (#3618). A pinned destination is a
            # standalone block that nothing is appended after.
            if candidate["destination"] != "pinned":
                fence = entry_open_fence(
                    candidate["content"],
                    f"Approved {candidate['kind']}",
                    ["formation-approved", candidate["kind"]],
                )
                if fence is not None:
                    raise click.ClickException(open_fence_refusal(fence))

            # Read as the daily-file entry is written (its title and tags carry
            # the candidate's kind); a pinned destination writes less than that.
            guard = privacy.enforce_write_guard(
                entry_guard_text(
                    candidate["content"],
                    f"Approved {candidate['kind']}",
                    ["formation-approved", candidate["kind"]],
                ),
                surface="cli_candidate_approve",
            )
            if guard.decision != "pass":
                raise click.ClickException("Candidate now fails the privacy gate")
            # The daily-file target is settled before the claim, not inside the
            # write: claim and release each record a transition, so a refusal
            # reached after claiming would leave history for a write that never
            # started. Computed once and reused below, so a midnight rollover
            # cannot split the exclusion check from the file it guards.
            daily_target: Path | None = None
            if candidate["destination"] != "pinned":
                from memtomem.memory_scope import (
                    MemoryScopeError,
                    require_user_base,
                    resolve_scope_target,
                )
                from memtomem.source_provenance import (
                    EXCLUDED_TARGET_DETAIL,
                    READ_ONLY_TARGET_DETAIL,
                )

                base = require_user_base(
                    comp.config.indexing.memory_dirs,
                    comp.config.indexing.project_memory_dirs,
                )
                # Judged where it resolves (#2807): this write takes no scope and
                # no confirmation, so a link at the day file must not carry it
                # out of the user tier.
                try:
                    daily_target = resolve_scope_target(
                        base,
                        f"{datetime.now(timezone.utc):%Y-%m-%d}.md",
                        scope="user",
                        project_memory_dirs=comp.config.indexing.project_memory_dirs,
                    )
                except MemoryScopeError as exc:
                    raise click.ClickException(str(exc)) from exc
                # #2488: an excluded target would take the append and re-index to
                # zeroed stats, leaving the entry unindexed.
                if comp.index_engine.is_excluded(daily_target):
                    raise click.ClickException(EXCLUDED_TARGET_DETAIL)
                if comp.index_engine.is_read_only_source(daily_target):
                    raise click.ClickException(READ_ONLY_TARGET_DETAIL)
            claimed = await comp.storage.claim_memory_candidate(candidate_id, reviewer, reason)
            if claimed is None:
                raise click.ClickException("Candidate state changed concurrently")
            write_location = "the durable destination"
            append_note: str | None = None
            appended_durable = False
            try:
                if candidate["destination"] == "pinned":
                    block = PinnedContextStore(
                        comp.config, project_root=_resolve_project_context_root(comp)
                    ).set(
                        f"candidate-{candidate_id[:8]}",
                        candidate["content"],
                        description=f"Approved {candidate['kind']} candidate",
                    )
                    write_location = str(block.source_path)
                else:
                    from memtomem.context._atomic import (
                        _CRUD_SIDECAR_LOCK_BUDGET_S,
                        async_writable_memory_file_lock,
                    )

                    # Settled before the claim for every non-pinned destination;
                    # an explicit raise rather than ``assert``, which ``-O`` strips.
                    if daily_target is None:
                        raise RuntimeError("daily target was not resolved before the claim")
                    target = daily_target
                    write_location = str(target)
                    from memtomem.tools.memory_mutation import preflight_refusal

                    async with async_writable_memory_file_lock(
                        target, resolved_append=True, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S
                    ):
                        # The re-index judges the whole file: refuse a file whose
                        # content may not be indexed before appending (the claim
                        # is released below, nothing was written).
                        refusal, judged = await preflight_refusal(
                            comp.index_engine,
                            target,
                            op="approve",
                            needs_valve=False,
                            surface="cli",
                        )
                        if refusal is not None:
                            raise click.ClickException(refusal.removeprefix("Error: "))
                        try:
                            appended, cancelled = await settle_thread_write(
                                "candidate approval append",
                                append_entry,
                                target,
                                candidate["content"],
                                title=f"Approved {candidate['kind']}",
                                tags=["formation-approved", candidate["kind"]],
                                judged=judged,
                            )
                            appended_durable = True
                            if cancelled is not None:
                                raise cancelled
                        except SourceChangedError as exc:
                            # Nothing was written: the claim is released below, as
                            # for a preflight refusal.
                            refusal = await refuse_changed_append(
                                comp.index_engine, target, judged, op="approve"
                            )
                            raise click.ClickException(refusal.removeprefix("Error: ")) from exc
                        except AppendRefusedError as exc:
                            # Nothing was written (#3916, #3985): the claim is released below,
                            # as for a preflight refusal.
                            raise click.ClickException(str(exc)) from exc
                        try:
                            stats = await comp.index_engine.index_file(
                                target,
                                ingress_guarded=True,
                                lock_held=True,
                                written_source=appended.source,
                            )
                            # Excluded or relinked while the entry was appended, or
                            # already open-fenced (#3632): on disk, so the approval
                            # stands; say so.
                            append_note = append_warning(stats, judged, appended)
                        except PrivacyRejection as exc:
                            # Appended, unindexed. Quarantine the claim rather than
                            # releasing it, or a re-approval appends it again.
                            detail = exc.mutation_detail(
                                "approve", outcome="appended", surface="cli"
                            )
                            # Stored, and read back by ``mem_candidate_list`` as
                            # well as here: it names no surface's command.
                            reason = exc.mutation_detail(
                                "approve", outcome="appended", surface="neutral"
                            )
                            # Recovery may already have moved the claim back to
                            # ``pending``; quarantine it from there too. A
                            # quarantine that raises must not reach the release
                            # below: the append is durable either way.
                            try:
                                quarantined: bool | None = (
                                    await comp.storage.mark_claimed_candidate_write_uncertain(
                                        candidate_id, actor="cli-approve", reason=reason
                                    )
                                    or await comp.storage.mark_memory_candidate_write_uncertain(
                                        candidate_id, actor="cli-approve", reason=reason
                                    )
                                )
                            except Exception:
                                quarantined = None
                            if quarantined is None:
                                suffix = (
                                    " The candidate could not be quarantined; do not re-approve it."
                                )
                            elif quarantined:
                                suffix = " Candidate moved to write_uncertain."
                            else:
                                suffix = " Candidate state changed again; inspect the review queue."
                            raise _WriteSettled(detail.removeprefix("Error: ") + suffix) from exc
            except _WriteSettled as exc:
                raise click.ClickException(str(exc)) from exc
            except (Exception, asyncio.CancelledError) as exc:
                if appended_durable:
                    quarantine_reason = (
                        "Durable write landed before approval was cancelled; "
                        "inspect the memory file and do not re-approve this candidate."
                        if isinstance(exc, asyncio.CancelledError)
                        else (
                            f"Durable write landed before approval failed ({type(exc).__name__}); "
                            "inspect the memory file and do not re-approve this candidate."
                        )
                    )

                    async def _quarantine() -> bool:
                        return bool(
                            await comp.storage.mark_claimed_candidate_write_uncertain(
                                candidate_id, actor="cli-approve", reason=quarantine_reason
                            )
                            or await comp.storage.mark_memory_candidate_write_uncertain(
                                candidate_id, actor="cli-approve", reason=quarantine_reason
                            )
                        )

                    q_outcome = await settle_async_outcome(
                        f"quarantine memory candidate {candidate_id}",
                        _quarantine(),
                    )
                    if not q_outcome.ok:
                        logger.warning(
                            "Failed to quarantine candidate %s after write",
                            candidate_id,
                            exc_info=q_outcome.error,
                        )
                else:
                    r_outcome = await settle_async_outcome(
                        f"release memory candidate {candidate_id}",
                        comp.storage.release_memory_candidate(candidate_id),
                    )
                    if not r_outcome.ok:
                        logger.warning(
                            "Failed to release candidate %s",
                            candidate_id,
                            exc_info=r_outcome.error,
                        )
                raise
            finalize_outcome = await settle_async_outcome(
                f"finalize memory candidate {candidate_id}",
                comp.storage.finalize_memory_candidate(candidate_id),
            )
            if not finalize_outcome.ok:
                if finalize_outcome.cancelled is not None:
                    raise finalize_outcome.cancelled
                raise click.ClickException(
                    "Durable write completed, but the approval claim could not be finalized "
                    "because the database writer stayed busy; inspect the memory file and do "
                    "not re-approve this candidate."
                ) from finalize_outcome.error
            if finalize_outcome.cancelled is not None:
                raise finalize_outcome.cancelled
            if not finalize_outcome.value:
                warning = (
                    "Durable write completed, but the approval claim was recovered "
                    "concurrently. The content already persists at "
                    f"{write_location}; inspect it before taking further action and "
                    "do not re-approve this candidate."
                )
                quarantined = await comp.storage.mark_memory_candidate_write_uncertain(
                    candidate_id, actor="cli-finalizer", reason=warning
                )
                suffix = (
                    " Candidate moved to write_uncertain."
                    if quarantined
                    else " Candidate state changed again; inspect the review queue."
                )
                raise click.ClickException(warning + suffix)
            approved: dict[str, object] = {"ok": True, "status": decision}
            if append_note is not None:
                approved["warning"] = append_note
            click.echo(json.dumps(approved))
            return
        else:
            changed = await comp.storage.decide_memory_candidate(
                candidate_id, decision, reviewer, reason
            )
            if not changed:
                raise click.ClickException("Candidate state changed concurrently")
        click.echo(json.dumps({"ok": True, "status": decision}))


class _WriteSettled(Exception):
    """An approval whose claim is already settled; the handler must not release it."""


@review.command("approve")
@click.argument("candidate_id")
@click.option("--reviewer", default="user", help="Who decided; recorded on the candidate.")
@click.option("--reason", default="", help="Optional note recorded with the decision.")
def approve(candidate_id: str, reviewer: str, reason: str) -> None:
    """Approve and persist a candidate."""
    from memtomem.cli._errors import raise_cli_error
    from memtomem.context._atomic import AppendLockError
    from memtomem.errors import ConfigError

    try:
        asyncio.run(_decide(candidate_id, "approved", reviewer, reason))
    except AppendLockError as exc:
        raise click.ClickException(str(exc)) from exc
    except ConfigError as e:
        raise_cli_error(e)


@review.command("reject")
@click.argument("candidate_id")
@click.option("--reviewer", default="user", help="Who decided; recorded on the candidate.")
@click.option(
    "--reason",
    default="",
    help="Why it was rejected. Required when the candidate is write_uncertain.",
)
def reject(candidate_id: str, reviewer: str, reason: str) -> None:
    """Reject without writing; uncertain writes require --reason."""
    asyncio.run(_decide(candidate_id, "rejected", reviewer, reason))
