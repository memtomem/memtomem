"""CLI: memtomem index <path>."""

from __future__ import annotations

import asyncio
import json as _json
from collections import Counter
from pathlib import Path

import click

# ``click.ParameterSource`` does not exist on the floor this package declares
# (``click>=8.1``): measured absent on 8.1.8 through 8.3.2 and present from
# 8.3.3. The lockfile pins a version that has the alias, so the suite cannot
# see the difference — import from the module that has always held it. Pinned
# by TestTheDeclaredClickFloorStillRuns.
from click.core import ParameterSource

from memtomem.cli._errors import exit_json_failure, raise_cli_error
from memtomem.constants import InvalidNameError, writable_namespace_arg


# See the note on ``SEARCH_EPILOG`` in ``cli/search.py`` for why ``\b`` is
# required here.
INDEX_EPILOG = """\
Examples:

\b
  mm index ./notes --recursive
  mm index ./notes --force --namespace shared
"""


@click.command(epilog=INDEX_EPILOG)
@click.argument("path", default=".", required=False)
@click.option("--recursive/--no-recursive", default=True, help="Recurse into subdirectories")
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Re-embed every chunk (use for embedding changes, index recovery, or "
        "scope re-resolution). Stored namespaces are preserved — use "
        "--reassign-namespaces to apply changed namespace rules."
    ),
)
@click.option(
    "--reassign-namespaces",
    "reassign_namespaces",
    is_flag=True,
    help=(
        "Re-resolve every file's namespace through the current path rules, "
        "overwriting the namespace its chunks are stored under (agent session "
        "namespaces included). Implies --force, so every chunk is re-embedded."
    ),
)
@click.option("--namespace", "-n", default=None, help="Target namespace")
@click.option(
    "--debounce-window",
    "debounce_window",
    type=click.FloatRange(min=0.0),
    default=None,
    metavar="SECONDS",
    help=(
        "Record PATH in the debounce queue and drain entries that have been silent "
        "at least SECONDS. Designed for hook callers (PostToolUse[Write]); rapid "
        "consecutive writes restart the window so a burst is indexed once at the end."
    ),
)
@click.option(
    "--flush",
    "do_flush",
    is_flag=True,
    help=(
        "Synchronously drain the debounce queue. Blocks until every queued file "
        "has been indexed (or recorded as an error). Worst-case latency ≈ queue "
        "depth × per-file index cost."
    ),
)
@click.option(
    "--status",
    "do_status",
    is_flag=True,
    help=(
        "Print a snapshot of the debounce queue (depth, oldest entry). Race-prone: "
        "concurrent hooks may modify the queue between this read and any later "
        "action; for correctness use --flush, not status-then-flush."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Emit one JSON line of the result (works with --debounce-window/--flush/--status).",
)
@click.option(
    "--force-unsafe",
    "force_unsafe",
    is_flag=True,
    help=(
        "Bypass the redaction gate for this bulk index — index files that trip "
        "secret-class patterns anyway (audit-logged). Off by default; the gate "
        "otherwise skips secret-bearing files and reports them (ADR-0006)."
    ),
)
def index(
    path: str,
    recursive: bool,
    force: bool,
    reassign_namespaces: bool,
    namespace: str | None,
    debounce_window: float | None,
    do_flush: bool,
    do_status: bool,
    as_json: bool,
    force_unsafe: bool,
) -> None:
    """Index files at PATH into the knowledge base.

    The debounce flags (``--debounce-window`` / ``--flush`` / ``--status``)
    are mutually exclusive with each other; ``--debounce-window`` and the
    plain index path are also mutually exclusive — pick recording for a
    later drain or indexing now.
    """
    modes = [debounce_window is not None, do_flush, do_status]
    if sum(modes) > 1:
        raise click.UsageError("--debounce-window, --flush, and --status are mutually exclusive.")
    if force_unsafe and any(modes):
        # The debounce queue carries only (path, namespace, force); it does not
        # thread force_unsafe, so accepting it there would silently ignore it.
        raise click.UsageError(
            "--force-unsafe only applies to direct indexing, not "
            "--debounce-window / --flush / --status."
        )
    if reassign_namespaces and namespace is not None:
        raise click.UsageError(
            "--reassign-namespaces cannot be combined with --namespace: an explicit "
            "namespace short-circuits the rules that reassignment exists to apply."
        )
    if reassign_namespaces and any(modes):
        # Same queue-shape limit as --force-unsafe, with a worse failure: the
        # entry would drain as a plain forced index, which now *preserves*
        # namespaces — the exact opposite of what was asked for.
        raise click.UsageError(
            "--reassign-namespaces only applies to direct indexing, not "
            "--debounce-window / --flush / --status."
        )
    # Before either branch: a debounced entry carries the namespace into a later
    # drain, so a refused name has to stop here, not in ``_index`` (#2933).
    try:
        namespace = writable_namespace_arg(namespace)
    except InvalidNameError as exc:
        raise click.BadParameter(str(exc), param_hint="'--namespace'") from exc

    # ``DebounceQueueError`` means the durable queue is unreadable or
    # internally inconsistent — a transient EACCES on the queue file, or a
    # clock step that backdates a live claim.  These reach the PostToolUse
    # hook (`mm index --debounce`), where an uncaught traceback would stall
    # reactive indexing on every subsequent invocation until a human found
    # and deleted the file.  Convert to a CLI error that names the queue and
    # the one-line recovery instead.
    from memtomem.indexing.debounce import DebounceQueueError, queue_path

    try:
        if do_status:
            _print_status(as_json=as_json)
            return

        if do_flush:
            _run_flush(as_json=as_json)
            return

        if debounce_window is not None:
            _run_debounce(
                path=path,
                window_seconds=debounce_window,
                namespace=namespace,
                force=force,
                as_json=as_json,
            )
            return
    except DebounceQueueError as exc:
        qp = queue_path()
        remedy = _QUEUE_REMEDIES.get(exc.kind, _QUEUE_REMEDIES["corrupt"]).format(path=qp)
        if as_json:
            # ``--json`` is a one-line machine contract; a failure on this path
            # must not be the one place that answers in prose.
            click.echo(
                _json.dumps(
                    {
                        "error": str(exc),
                        "error_kind": exc.kind,
                        "queue_path": str(qp),
                        "remediation": remedy,
                    }
                )
            )
            raise click.exceptions.Exit(1) from exc
        raise click.ClickException(f"{exc}\n{remedy}") from exc
    except Exception as e:
        # A storage failure while draining (#2589); ``Exit`` from a drain
        # that reported errors passes through ``exit_json_failure`` /
        # ``raise_cli_error`` untouched.
        if as_json:
            exit_json_failure(e, shape="error")
        raise_cli_error(e)

    _warn_on_implicit_path(path)

    try:
        asyncio.run(
            _index(
                path,
                recursive,
                force,
                namespace,
                force_unsafe,
                reassign_namespaces=reassign_namespaces,
            )
        )
    except click.ClickException:
        raise
    except Exception as e:
        raise_cli_error(e)


def _warn_on_implicit_path(path: str) -> None:
    """Say which directory a bare ``mm index`` is about to walk.

    ``PATH`` defaults to ``.``, so running ``mm index`` inside a code
    repository indexes the repository — not the configured memory directory,
    which is what someone following a setup guide means. The walk then pulls
    in test fixtures and tooling files, the redaction gate blocks the ones
    carrying secret-class patterns, and the command exits 1 with a refusal
    that reads as a broken install rather than a mis-aimed command.

    The agent-facing surface already refuses to lean on the default (the
    OpenCode workflow template tells the model to require an explicit path);
    this gives the CLI the same explicitness without breaking the scripts
    that legitimately pass no path. It goes to stderr so ``--json`` and every
    other stdout contract is untouched, and it fires only for a direct index:
    ``--status`` / ``--flush`` / ``--debounce-window`` all return earlier.
    """
    source = click.get_current_context().get_parameter_source("path")
    if source is not ParameterSource.DEFAULT:
        return
    resolved = Path(path).resolve()
    click.echo(f"Indexing {resolved} (no PATH given, so the current directory).", err=True)
    click.echo(
        "  → to index your memory directory instead, name it: mm index <path>"
        "  (mm status lists the configured ones)",
        err=True,
    )


async def _index(
    path: str,
    recursive: bool,
    force: bool,
    namespace: str | None,
    force_unsafe: bool = False,
    *,
    reassign_namespaces: bool = False,
) -> None:
    """Stream-index ``path`` with a live progress bar (issue #656).

    Uses the shared :func:`memtomem.cli._index_progress.run_with_progress`
    helper introduced when the ``mm init`` wizard's seed flow was upgraded
    to the streaming surface (#740) — same throttled chunk-progress label,
    same lazy-bar creation, same per-file unit length. The non-stream
    :meth:`IndexEngine.index_path` API is preserved for the debounce
    closure (``_make_indexer``) and other internal callers (tests, MCP
    ``mem_index``); progress UI in those paths would be noise rather
    than signal.

    Cancellation: ``Ctrl-C`` inside the stream propagates as
    :class:`KeyboardInterrupt` through ``asyncio.run`` — caught here to
    print the legacy resume hint pointing back at ``mm index <path>``
    (idempotent re-run via content-hash dedup, same as before).

    Summary line shape ("Indexed N file(s): …") is unchanged from the
    pre-stream implementation since scripts may grep it; the helper
    aggregates ``deleted`` and ``duration_ms`` from the stream's
    ``complete`` events so the format is preserved verbatim."""
    from memtomem.cli._index_progress import (
        print_blocked_summary,
        print_exempted_summary,
        print_index_errors,
        print_day_file_name_advisory,
        print_missing_vector_advisory,
        print_namespace_advisory,
        run_with_progress,
        unsupported_file_message,
    )
    from memtomem.storage.sqlite_helpers import resolve_path

    resolved = resolve_path(Path(path).expanduser())

    if reassign_namespaces:
        click.secho(
            "  --reassign-namespaces implies --force: every chunk will be re-embedded.",
            fg="yellow",
        )

    try:
        agg = await run_with_progress(
            [resolved],
            label="  Indexing",
            recursive=recursive,
            force=force,
            namespace=namespace,
            force_unsafe=force_unsafe,
            reassign_namespaces=reassign_namespaces,
        )
    except KeyboardInterrupt:
        click.echo()
        click.secho(f"  Cancelled. Resume with: mm index {resolved}", fg="yellow")
        raise click.exceptions.Exit(130)

    # Format string preserved verbatim from the pre-stream implementation —
    # downstream scripts may parse this. ``duration_ms`` accumulates across
    # multi-path runs (single-path here, so it's just the one stream's
    # duration). Summary line follows the bar so click's
    # progressbar.__exit__ has already cleaned up the trailing carriage
    # return; an explicit ``click.echo()`` separates them cleanly when the
    # bar actually rendered. Bar-rendered comes from the helper (issue #743 —
    # was previously gated on ``expected_total > 0``, which itself counted
    # ``.md`` files only and thus suppressed the separator on legitimate
    # non-``.md`` indexes).
    if agg["bar_rendered"]:
        click.echo()
    if agg["unsupported"]:
        for file in agg["unsupported"]:
            click.secho(unsupported_file_message(file), fg="yellow", err=True)
        if agg["deleted"]:
            click.echo(f"Removed {agg['deleted']} chunk(s) that an earlier run stored for it.")
        raise click.exceptions.Exit(1)
    click.echo(
        f"Indexed {agg['total_files']} file(s): "
        f"{agg['indexed']} new, {agg['skipped']} unchanged, "
        f"{agg['deleted']} deleted ({agg['duration_ms']:.0f}ms)"
    )
    # ADR-0006 PR-A: shared reporters keep the blocked-files block and the
    # non-redaction error lines byte-identical across the CLI bulk surfaces.
    print_blocked_summary(
        blocked=agg["blocked"],
        blocked_paths=agg["blocked_paths"],
        blocked_project_shared=agg["blocked_project_shared"],
        bypass_hint=(
            "re-run with --force-unsafe to index the non-project_shared "
            "files anyway (audit-logged)."
        ),
    )
    print_exempted_summary(
        exempted=agg["exempted"],
        exempted_paths=agg["exempted_paths"],
    )
    print_namespace_advisory(
        preserved_against_rules=agg["namespaces_preserved_against_rules"],
        reassigned=agg["namespaces_reassigned"],
        moves=agg["namespace_moves"],
        reassign_hint=f"mm index --reassign-namespaces {resolved}",
        system_namespace_prefixes=agg["system_namespace_prefixes"],
    )
    print_day_file_name_advisory(
        restored=agg["namespaces_restored_from_name"],
        undecoded=agg["day_file_names_undecoded"],
    )
    if agg["retired_files_with_text"]:
        from memtomem.memory_scope import retired_text_note

        click.echo(f"  {retired_text_note(agg['retired_files_with_text'])}")
    print_missing_vector_advisory(
        chunks_missing_vectors=agg["chunks_missing_vectors"],
        force_hint=f"mm index --force {resolved}",
    )
    print_index_errors(
        agg["errors"],
        retryable_errors=agg["retryable_errors"],
        retry_hint="re-run the same `mm index` command once the cause is gone.",
    )
    if agg["errors"] or agg["blocked"]:
        raise click.exceptions.Exit(1)


#: Remediation text per ``DebounceQueueError.kind``.  Deliberately not one
#: blanket "delete the queue": that answer contradicts the
#: ``unsupported_version`` refusal, which exists to *prevent* the data loss
#: deleting it would cause, and it is the wrong advice for a permissions
#: problem the file's contents survived.
_QUEUE_REMEDIES: dict[str, str] = {
    "unreadable": (
        "The queue file could not be read. Check its permissions and ownership "
        "({path}); its contents are intact, so do not delete it."
    ),
    "corrupt": (
        "The queue file does not parse. Rename it to reset the queue — it is "
        "at {path}, and any name outside that path will do — then re-run "
        "`mm index` over the paths edited since the last successful run, "
        "because the reset drops whatever was still queued."
    ),
    "unsupported_version": (
        "The queue was written by a newer memtomem and is being refused rather "
        "than rewritten in an older shape. Upgrade memtomem; do not delete "
        "{path}, which would discard the queued paths this refusal protects."
    ),
    "claim": (
        "A queue claim is missing or dated ahead of this clock. If the system "
        "clock stepped backwards, re-run once it has settled; otherwise rename "
        "{path} and re-run `mm index` over the paths edited since the last "
        "successful run."
    ),
}


def _print_status(*, as_json: bool) -> None:
    from memtomem.indexing import debounce

    snap = debounce.status_snapshot()
    if as_json:
        click.echo(
            _json.dumps(
                {
                    "depth": snap.depth,
                    "oldest_first_seen": snap.oldest_first_seen,
                    "oldest_path": snap.oldest_path,
                    "queue_path": str(snap.queue_path),
                }
            )
        )
        return
    click.echo(f"Debounce queue: {snap.queue_path}")
    click.echo(f"  Depth: {snap.depth}")
    if snap.oldest_path is not None:
        click.echo(f"  Oldest: {snap.oldest_path} (first seen {snap.oldest_first_seen})")


def _run_flush(*, as_json: bool) -> None:
    from memtomem.indexing import debounce

    async def _flush_async() -> debounce.DrainResult:
        from memtomem.cli._bootstrap import cli_components

        async with cli_components() as comp:
            return await debounce.drain_all(indexer=_make_indexer(comp))

    result = asyncio.run(_flush_async())
    _print_drain_result(result, as_json=as_json, label="Flushed")
    if result.errors or result.dropped:
        raise click.exceptions.Exit(1)


def _run_debounce(
    *,
    path: str,
    window_seconds: float,
    namespace: str | None,
    force: bool,
    as_json: bool,
) -> None:
    from memtomem.indexing import debounce

    abs_path = str(Path(path).expanduser().resolve())
    debounce.enqueue(abs_path, namespace=namespace, force=force)

    async def _drain_async() -> debounce.DrainResult:
        from memtomem.cli._bootstrap import cli_components

        async with cli_components() as comp:
            return await debounce.drain_ready(
                window_seconds=window_seconds, indexer=_make_indexer(comp)
            )

    result = asyncio.run(_drain_async())
    _print_drain_result(
        result,
        as_json=as_json,
        label=f"Debounced (window={window_seconds}s, queued={abs_path})",
    )
    if result.errors or result.dropped:
        raise click.exceptions.Exit(1)


class _IndexingStatsError(RuntimeError):
    """Carry a structured indexing failure's retry classification to drain."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


def _make_indexer(comp):
    """Return an awaitable that indexes a single absolute path with the
    queue entry's namespace/force. Closes over the bootstrapped components
    so the drain functions don't depend on the CLI bootstrap module.

    ``index_path`` aggregates per-file outcomes into ``IndexingStats``. Every
    reported error or privacy block becomes a classified drain failure so hook
    automation cannot claim success. Retryable failures consume the queue's
    bounded budget; permanent inputs are dropped immediately and loudly with a
    direct ``mm index <path>`` remediation. Excluded, unsupported, or
    already-removed inputs return ``"skipped"`` and leave the queue without
    being mislabeled as indexed."""

    from memtomem.storage.sqlite_helpers import is_link_loop, resolve_path

    async def _do(path_str: str, namespace: str | None, force: bool) -> str:
        target = resolve_path(Path(path_str).expanduser())
        if is_link_loop(target):
            # A queued source that became a symlink loop may be repaired, so it
            # stays queued within the retry budget rather than leaving as
            # "skipped" (#2843). Before ``resolve_path``, 3.12 raised here and
            # the drain retained it the same way.
            raise _IndexingStatsError("the source is a symbolic link loop", retryable=True)
        existed_as_file = target.is_file()
        if target.is_dir():
            stats = await comp.index_engine.index_path(
                target,
                recursive=False,
                force=force,
                namespace=namespace,
                path_scope="explicit",
            )
        else:
            stats = await comp.index_engine.index_file(
                target,
                force=force,
                namespace=namespace,
                path_scope="explicit",
            )
        unread = getattr(stats, "unread_files", ())
        if stats.blocked_files or stats.errors or unread:
            # ``stats.errors`` holds the redaction_blocked message(s) for the
            # blocked file(s); surface them (never the matched bytes).
            raise _IndexingStatsError(
                "; ".join([*stats.errors, *unread]) or "indexing blocked",
                # A directory can return permanent and retryable failures in
                # one pass. Retain it while any child still warrants retry;
                # once that child succeeds a permanent remainder drops next.
                retryable=bool(stats.retryable_errors or unread),
            )
        if stats.total_files == 0 or (
            not existed_as_file and stats.deleted_chunks == 0 and not target.is_dir()
        ):
            return "skipped"
        is_unsupported = getattr(comp.index_engine, "is_unsupported_file", None)
        if is_unsupported is not None and is_unsupported(target):
            return "skipped"
        return "indexed"

    return _do


def _partition_drain_failures(
    failures: list[tuple[str, str]], retryable_subset: list[tuple[str, str]]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Partition an ordered same-entry subset without collapsing duplicates.

    Current drains send explicit permanent failures straight to ``dropped``;
    the permanent ``errors`` side remains defensive for older/custom
    ``DrainResult`` producers that still populate the historical list.
    """
    remaining = Counter(retryable_subset)
    permanent: list[tuple[str, str]] = []
    retryable: list[tuple[str, str]] = []
    for item in failures:
        if remaining[item] > 0:
            retryable.append(item)
            remaining[item] -= 1
        else:
            permanent.append(item)
    return permanent, retryable


def _print_drain_result(result, *, as_json: bool, label: str) -> None:
    if as_json:
        click.echo(
            _json.dumps(
                {
                    "indexed": result.indexed,
                    "skipped": result.skipped,
                    "errors": [{"path": p, "message": m} for p, m in result.errors],
                    "retryable_errors": [
                        {"path": p, "message": m} for p, m in result.retryable_errors
                    ],
                    "dropped": [{"path": p, "message": m} for p, m in result.dropped],
                    "retryable_dropped": [
                        {"path": p, "message": m} for p, m in result.retryable_dropped
                    ],
                    "remaining": result.remaining,
                }
            )
        )
        return
    click.echo(f"{label}")
    click.echo(f"  Indexed: {len(result.indexed)}")
    click.echo(f"  Skipped: {len(result.skipped)}")
    if result.errors:
        click.echo(f"  Errors: {len(result.errors)}")
        permanent_errors, retryable_errors = _partition_drain_failures(
            result.errors, result.retryable_errors
        )
        for p, m in permanent_errors:
            click.echo(click.style(f"    ERROR: {p}: {m}", fg="red"))
        for p, m in retryable_errors:
            click.echo(click.style(f"    ERROR (retryable): {p}: {m}", fg="yellow"))
        if retryable_errors:
            click.secho(
                "  → These stay queued. Fix the cause named above; the next drain retries them.",
                fg="yellow",
            )
    if result.dropped:
        from memtomem.indexing.debounce import _MAX_DRAIN_ATTEMPTS

        permanent_dropped, retryable_dropped = _partition_drain_failures(
            result.dropped, result.retryable_dropped
        )
        if permanent_dropped:
            click.echo(f"  Dropped (permanent): {len(permanent_dropped)}")
        for p, m in permanent_dropped:
            click.echo(click.style(f"    {p}: {m} — fix the cause, then: mm index {p}", fg="red"))
        if retryable_dropped:
            click.echo(
                f"  Dropped after {_MAX_DRAIN_ATTEMPTS} retryable attempts: "
                f"{len(retryable_dropped)}"
            )
        for p, m in retryable_dropped:
            click.echo(
                click.style(
                    f"    ERROR (retryable): {p}: {m} — fix the cause, then: mm index {p}",
                    fg="yellow",
                )
            )
    click.echo(f"  Remaining in queue: {result.remaining}")
