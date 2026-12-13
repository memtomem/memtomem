"""Tool: mem_fetch — fetch a URL and index its content."""

from __future__ import annotations

import asyncio

from memtomem.constants import writable_namespace_arg
from memtomem.errors import ConfigError
from memtomem.memory_scope import MemoryScopeError, require_user_base, resolve_scope_target
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.server.tools._provenance import (
    capture_session_and_namespace,
    mark_provenance_incomplete,
    record_write_provenance,
)


@mcp.tool()
@tool_handler
@register("importers")
async def mem_fetch(
    url: str,
    tags: list[str] | None = None,
    namespace: str | None = None,
    force_unsafe: bool = False,
    ctx: CtxType = None,
) -> str:
    """Fetch a URL, convert to markdown, and index it for search.

    Supports HTML pages (converted to markdown), plain text, and raw content.
    The fetched content is saved as a .md file in the first memory directory
    and immediately indexed.

    Args:
        url: The URL to fetch and index
        tags: Optional tags to apply to indexed chunks
        namespace: Namespace for indexed chunks (default: config default)
        force_unsafe: Bypass the redaction guard when the fetched page matches a
            secret pattern. The bypass is recorded with a ``bypassed``
            outcome and an audit line (see ``mem_add_redaction_stats``).
            It never applies to a ``project_shared`` destination — that
            combination is hard-refused, because git history cannot be
            retracted from clones.
    """
    namespace = writable_namespace_arg(namespace)
    from memtomem.indexing.url_fetcher import fetch_url_with_text

    if not url.startswith(("http://", "https://")):
        return "Error: URL must start with http:// or https://"

    app = await _get_app_initialized(ctx)
    try:
        memory_dir = require_user_base(
            app.config.indexing.memory_dirs, app.config.indexing.project_memory_dirs
        )
        # Judge the resolved destination (#3982): a link at ``_fetched`` can
        # redirect the write into a registered project tier while the spelled
        # path still classifies as ``user``.
        output_dir = resolve_scope_target(
            memory_dir,
            "_fetched",
            scope="user",
            project_memory_dirs=app.config.indexing.project_memory_dirs,
        )
    except (ConfigError, MemoryScopeError) as exc:
        return f"Error: {exc}"

    from memtomem.config import classify_scope
    from memtomem.indexing.url_fetcher import FetchPrivacyError, FetchTargetRefusedError
    from memtomem.source_provenance import EXCLUDED_TARGET_DETAIL, READ_ONLY_TARGET_DETAIL

    scope, _ = classify_scope(output_dir, app.config.indexing.project_memory_dirs)
    try:
        file_path, fetched_text = await fetch_url_with_text(
            url,
            output_dir,
            force_unsafe=force_unsafe,
            scope=scope,
            index_guard=app.index_engine,
        )
    except FetchPrivacyError:
        return "Fetch blocked by the redaction guard; no file was written."
    except FetchTargetRefusedError as exc:
        # #2488: refused before the write, so nothing is on disk to clean up.
        if exc.reason == "excluded":
            return f"Error: {EXCLUDED_TARGET_DETAIL}"
        if exc.reason == "read_only":
            return f"Error: {READ_ONLY_TARGET_DETAIL}"
        if exc.reason == "symlink":
            return (
                f"Error: the fetch destination {exc.path} is a symbolic link; nothing was "
                "written. Remove the link to fetch this URL."
            )
        # Every reason above is handled; a new one must not inherit the last
        # message and tell the user to remove a link that is not there.
        return f"Error: the fetch destination {exc.path} was refused ({exc.reason})."
    except Exception as exc:
        return f"Error fetching URL: {exc}"

    # Index the fetched file. The fetch guarded the exact text it wrote; the
    # engine judges the file again under its own scope, and ``valve_text`` keeps
    # a ``force_unsafe`` fetch's valve to those bytes, since another writer could
    # touch the file before this index reads it. A refused page is saved but not
    # indexed, and surfaced here instead of silently reporting success.
    from memtomem.indexing.engine import PrivacyRejection, privacy_remedy

    # The gauge closes only after the tag merge below: that re-upserts the
    # very chunks the provenance ids name, so "the write has landed" is not
    # true until it is done.
    async with app.write_in_flight():
        # One ``_session_lock`` acquisition for both — see ``_mem_add_core``.
        provenance_session_id, effective_ns = await capture_session_and_namespace(app, namespace)
        # From the index on, an exit that skips the provenance event — a
        # cancellation included, which ``except Exception`` would let past — may
        # leave committed chunks no event names (#3939). Flag inside the gauge,
        # as ``mem_index`` does: the ticket is released after this.
        try:
            try:
                stats = await app.index_engine.index_file(
                    file_path,
                    namespace=effective_ns,
                    ingress_guarded=True,
                    force_unsafe=force_unsafe,
                    valve_text=fetched_text,
                )
            except PrivacyRejection as exc:
                # The engine commits a redaction hold over the page's older
                # chunks before it raises, and no event names that change.
                # ``held`` is True once the hold ran, even over no rows; as in
                # ``mem_add_import``, that can only weaken the session's claim.
                if exc.held:
                    await mark_provenance_incomplete(app, provenance_session_id)
                app.search_pipeline.invalidate_cache()
                remedy = privacy_remedy(
                    "mcp", path=exc.path, bypassable=exc.scope != "project_shared"
                )
                # Nothing was indexed, so there is no provenance to record.
                return (
                    f"Fetched but NOT indexed — blocked by the redaction guard: {url}\n"
                    f"- Saved to: {file_path}\n"
                    f"- Secret-pattern hits: {exc.hit_count}. Review the file. {remedy}"
                )

            # Apply tags if provided
            if tags and stats.indexed_chunks > 0:
                chunks = await app.storage.list_chunks_by_source(file_path)
                updated = []
                for c in chunks:
                    merged = set(c.metadata.tags) | set(tags)
                    if merged != set(c.metadata.tags):
                        c.metadata = c.metadata.__class__(
                            **{
                                **{
                                    f: getattr(c.metadata, f)
                                    for f in c.metadata.__dataclass_fields__
                                },
                                "tags": tuple(sorted(merged)),
                            }
                        )
                        updated.append(c)
                if updated:
                    await app.storage.upsert_chunks(updated)

            await record_write_provenance(
                app,
                session_id=provenance_session_id,
                event_type="fetch",
                stats=stats,
            )
        except (Exception, asyncio.CancelledError):
            await mark_provenance_incomplete(app, provenance_session_id)
            app.search_pipeline.invalidate_cache()
            raise

    app.search_pipeline.invalidate_cache()

    return (
        f"Fetched and indexed: {url}\n"
        f"- Saved to: {file_path}\n"
        f"- Chunks indexed: {stats.indexed_chunks}"
    )
