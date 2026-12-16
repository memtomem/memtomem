"""Context gateway — MCP server definitions CRUD, diff, and project fan-out."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from memtomem.config import TargetScope
from memtomem.memory_scope import ProjectEntryRelinked
from memtomem.context._abandon import abandon_sync_on_exit
from memtomem.context._atomic import atomic_write_text
from memtomem.context._names import validate_name
from memtomem.context.mcp_servers import (
    CANONICAL_MCP_SERVER_ROOT,
    MCP_RUNTIME,
    McpServerParseError,
    McpServerPrivacyError,
    canonical_mcp_server_path,
    diff_mcp_servers,
    format_mcp_server_definition,
    generate_all_mcp_servers,
    list_canonical_mcp_servers,
    parse_canonical_mcp_server,
    parse_mcp_server_text,
    scan_mcp_server_text,
)
from memtomem.web.routes._artifact_common import UntargetedSyncRequest, mtime_conflict_response
from memtomem.web.routes._errors import _error
from memtomem.web.routes._locks import _gateway_lock
from memtomem.web.routes._sync_phase import SyncPhaseError
from memtomem.web.routes.context_gateway import _safe_rel, read_text_lenient, sanitize_diff_reason
from memtomem.web.routes.context_projects import (
    resolve_scope_root,
    resolve_writable_scope_root,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["context-mcp-servers"])


def _reject_non_shared_write(target_scope: TargetScope, action: str) -> None:
    """Guard a *write* (create/update/delete/sync) to project_shared only.

    Writes reject non-shared tiers **by design** (ADR-0011 §1 table note):
    an MCP server canonical can only live in project_shared — unlike the
    skills/commands/agents routes, which #1263 opened to ``user`` behind
    the host-write confirm, this is not a deferred v1 narrowing. Reads
    intentionally do NOT call this — they return an empty/absent result
    for other tiers instead (see ``list_mcp_servers``), so a tier switch
    never turns the panel into a load-failed state.
    """
    if target_scope != "project_shared":
        raise _error(
            400,
            "validation",
            (
                f"{action} is supported only on project_shared — MCP server "
                f"canonicals are project_shared-only by design (ADR-0011 §1); "
                f"got target_scope={target_scope!r}."
            ),
            reason_code="non_shared_write_rejected",
        )


@router.get("/context/mcp-servers")
async def list_mcp_servers(
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to list. Only project_shared is supported in v1.",
    ),
) -> dict:
    # Reads (unlike writes) must never 400 on a tier switch — that turns the
    # generic ``loadCtxList`` panel into a load-failed state. MCP server
    # canonicals only ever reside in project_shared (``.memtomem/mcp-servers/``),
    # so for other tiers there is simply nothing to list: return empty, mirroring
    # the overview / projects-counts path (``mcp_servers: 0`` for non-shared) and
    # the skills/commands/agents read convention (only their writes reject).
    if target_scope != "project_shared":
        return {
            "mcp-servers": [],
            "canonical_root": CANONICAL_MCP_SERVER_ROOT,
            "scanned_dirs": [".mcp.json"],
        }
    diff_by_name: dict[str, list[dict]] = {}
    for row in diff_mcp_servers(project_root):
        entry: dict[str, object] = {"runtime": row[0], "status": row[2]}
        reason = sanitize_diff_reason(getattr(row, "reason", None), project_root)
        if reason:
            entry["reason"] = reason
        diff_by_name[row[1]] = [entry]
    servers: list[dict[str, object]] = []
    canonical_names: set[str] = set()
    for path in list_canonical_mcp_servers(project_root):
        name = path.stem
        canonical_names.add(name)
        servers.append(
            {
                "name": name,
                "canonical_path": _safe_rel(path, project_root),
                "target_scope": target_scope,
                "runtimes": diff_by_name.get(name, []),
            }
        )
    # Runtime-only servers — entries diff_mcp_servers found beyond the
    # canonical set (``missing canonical`` from .mcp.json, plus ``invalid
    # name`` strays on either side). Mirror of the skills list route; without
    # these rows the panel implies no servers exist beyond canonicals
    # (#1247 id 31).
    for name, runtimes in diff_by_name.items():
        if name not in canonical_names:
            servers.append(
                {
                    "name": name,
                    "canonical_path": None,
                    "target_scope": target_scope,
                    "runtimes": runtimes,
                }
            )
    return {
        "mcp-servers": servers,
        "canonical_root": CANONICAL_MCP_SERVER_ROOT,
        "scanned_dirs": [".mcp.json"],
    }


@router.get("/context/mcp-servers/{name}")
async def read_mcp_server(
    name: str,
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to read from. Only project_shared is supported in v1.",
    ),
) -> dict:
    name = validate_name(name, kind="MCP server")
    # No MCP server canonical exists outside project_shared — surface it as a
    # plain 404 (KeyError) rather than a 400, keeping reads tier-tolerant like
    # the list route above and the skills/commands/agents read endpoints.
    if target_scope != "project_shared":
        raise _error(404, "missing", f"MCP server {name!r} not found")
    path = canonical_mcp_server_path(project_root, name)
    if not path.is_file():
        raise _error(404, "missing", f"MCP server {name!r} not found")
    content = path.read_text(encoding="utf-8")
    fields = {}
    try:
        parsed = parse_canonical_mcp_server(path)
        fields = {
            "command": parsed.definition.get("command", ""),
            "args_count": len(parsed.definition.get("args") or []),
            "env_count": len(parsed.definition.get("env") or {}),
        }
    except McpServerParseError:
        pass
    return {
        "name": name,
        "content": content,
        "mtime_ns": str(path.stat().st_mtime_ns),
        "fields": fields,
        "target_scope": target_scope,
        "layout": "flat",
    }


class McpServerCreateRequest(BaseModel):
    name: str
    content: str


@router.post("/context/mcp-servers")
async def create_mcp_server(
    body: McpServerCreateRequest,
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to create in. Only project_shared is supported in v1.",
    ),
) -> dict:
    _reject_non_shared_write(target_scope, "Create MCP server")
    name = validate_name(body.name, kind="MCP server")
    path = canonical_mcp_server_path(project_root, name)
    try:
        parse_mcp_server_text(body.content, name=name, source=path)
        scan_mcp_server_text(
            body.content,
            source_path=path,
            project_root=project_root,
            surface="web_context_mcp_servers_create",
        )
        async with asyncio.timeout(60):
            async with _gateway_lock:
                if path.exists():
                    raise _error(
                        409,
                        "conflict",
                        f"MCP server '{name}' already exists",
                        reason_code="already_exists",
                    )
                atomic_write_text(path, body.content)
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "MCP server create timed out — another gateway operation may be in progress",
        )
    except McpServerParseError as exc:
        # Path-free detail at the loopback boundary (#1412): a syntax error
        # embeds the resolved canonical path in ``str(exc)``. ``raise … from``
        # keeps the full message in the server log.
        raise _error(422, "parse", exc.safe_message) from exc
    except McpServerPrivacyError as exc:
        # #1651: hoist reason_code as a top-level sibling (the byte-identical
        # string detail stays issue-pinned) so the web editor localizes the
        # block, matching the sync path below and the per-kind editors. MCP
        # servers are project_shared-only (ADR-0011 §1), so the client picks an
        # MCP-specific hint that omits the user-tier remediation.
        raise SyncPhaseError(
            422, str(exc), error_kind="validation", reason_code="privacy_blocked"
        ) from exc
    return {"name": name, "canonical_path": _safe_rel(path, project_root)}


class McpServerUpdateRequest(BaseModel):
    content: str
    mtime_ns: str
    force: bool = False


async def _update_mcp_server_impl(
    name: str,
    body: McpServerUpdateRequest,
    project_root: Path,
    target_scope: TargetScope,
) -> JSONResponse:
    _reject_non_shared_write(target_scope, "Update MCP server")
    name = validate_name(name, kind="MCP server")
    path = canonical_mcp_server_path(project_root, name)
    if not path.is_file():
        raise _error(404, "missing", f"MCP server {name!r} not found")
    try:
        body_mtime_ns = int(body.mtime_ns)
    except ValueError:
        raise _error(422, "validation", f"Invalid mtime_ns: {body.mtime_ns!r}") from None

    try:
        parse_mcp_server_text(body.content, name=name, source=path)
        scan_mcp_server_text(
            body.content,
            source_path=path,
            project_root=project_root,
            surface="web_context_mcp_servers_update",
        )
        async with asyncio.timeout(60):
            async with _gateway_lock:
                current_mtime_ns = path.stat().st_mtime_ns
                if current_mtime_ns != body_mtime_ns:
                    if not body.force:
                        return mtime_conflict_response(current_mtime_ns)
                    logger.warning(
                        "force-save bypassed mtime check on %s "
                        "(client_mtime_ns=%s server_mtime_ns=%s)",
                        path,
                        body_mtime_ns,
                        current_mtime_ns,
                    )
                atomic_write_text(path, body.content)
                new_mtime_ns = path.stat().st_mtime_ns
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "MCP server update timed out — another gateway operation may be in progress",
        )
    except McpServerParseError as exc:
        # Path-free detail at the loopback boundary (#1412); see create route.
        raise _error(422, "parse", exc.safe_message) from exc
    except McpServerPrivacyError as exc:
        # #1651: hoist reason_code as a top-level sibling (the byte-identical
        # string detail stays issue-pinned) so the web editor localizes the
        # block, matching the sync path below and the per-kind editors. MCP
        # servers are project_shared-only (ADR-0011 §1), so the client picks an
        # MCP-specific hint that omits the user-tier remediation.
        raise SyncPhaseError(
            422, str(exc), error_kind="validation", reason_code="privacy_blocked"
        ) from exc
    return JSONResponse(content={"name": name, "mtime_ns": str(new_mtime_ns)})


@router.put("/context/mcp-servers/{name}")
async def update_mcp_server(
    name: str,
    body: McpServerUpdateRequest,
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to update. Only project_shared is supported in v1.",
    ),
) -> JSONResponse:
    return await _update_mcp_server_impl(name, body, project_root, target_scope)


@router.patch("/context/mcp-servers/{name}")
async def patch_mcp_server(
    name: str,
    body: McpServerUpdateRequest,
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to update. Only project_shared is supported in v1.",
    ),
) -> JSONResponse:
    return await _update_mcp_server_impl(name, body, project_root, target_scope)


@router.delete("/context/mcp-servers/{name}")
async def delete_mcp_server(
    name: str,
    cascade: bool = Query(False),
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to delete from. Only project_shared is supported in v1.",
    ),
) -> dict:
    _reject_non_shared_write(target_scope, "Delete MCP server")
    name = validate_name(name, kind="MCP server")
    path = canonical_mcp_server_path(project_root, name)
    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                removed: list[str] = []
                skipped: list[dict[str, str]] = []
                if path.is_file():
                    try:
                        path.unlink()
                        removed.append(_safe_rel(path, project_root))
                    except OSError as exc:
                        # ``str(exc)`` embeds the absolute canonical path
                        # (``OSError`` carries ``.filename``); sanitize it like
                        # the skills/commands/agents delete legs so the skip
                        # reason never leaks it to the loopback dashboard (#1412).
                        skipped.append(
                            {
                                "path": _safe_rel(path, project_root),
                                "reason": sanitize_diff_reason(str(exc), project_root) or "",
                            }
                        )
                if cascade:
                    mcp_path = project_root / ".mcp.json"
                    if mcp_path.is_file():
                        # Keep v1 conservative: delete only canonical; runtime
                        # entry cleanup belongs in a follow-up with conflict UI.
                        skipped.append(
                            {
                                "path": _safe_rel(mcp_path, project_root),
                                "reason": "cascade delete for .mcp.json entries is not supported in v1",
                            }
                        )
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "MCP server delete timed out — another gateway operation may be in progress",
        )
    return {"deleted": removed, "skipped": skipped}


@router.get("/context/mcp-servers/{name}/diff")
async def diff_mcp_server(
    name: str,
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to diff. Only project_shared is supported in v1.",
    ),
) -> dict:
    name = validate_name(name, kind="MCP server")
    # Tier-tolerant read (see ``list_mcp_servers``): outside project_shared
    # there is no canonical to compare, so report ``missing canonical`` rather
    # than 400. The UI never reaches this in a non-shared tier (the list is
    # empty there), but a direct call stays consistent with the read routes.
    if target_scope != "project_shared":
        return {
            "name": name,
            "canonical_content": None,
            "canonical_path": None,
            "runtimes": [
                {"runtime": MCP_RUNTIME, "status": "missing canonical", "runtime_content": None}
            ],
        }
    path = canonical_mcp_server_path(project_root, name)
    canonical_content = None
    canonical_definition = None
    reason: str | None = None
    if path.is_file():
        # Lenient read — a non-UTF-8 or unreadable canonical must render a
        # diagnosable parse-error pane, not crash the endpoint.
        canonical_content = read_text_lenient(path)
        if canonical_content is None:
            reason = sanitize_diff_reason(f"unreadable: {path}", project_root)
            canonical_content = ""
        else:
            try:
                canonical_definition = parse_mcp_server_text(
                    canonical_content, name=name, source=path
                ).definition
            except McpServerParseError as exc:
                # Canonical-side parse failure — the reason names the
                # canonical file (#1229 U7; previously discarded). Use the
                # path-free twin (#1412): ``sanitize_diff_reason`` strips the
                # project root, but only when it prefix-matches the resolved
                # canonical path (macOS ``/tmp``→``/private/tmp`` defeats it);
                # ``safe_message`` is path-free at the source regardless.
                reason = sanitize_diff_reason(exc.safe_message, project_root)

    # Runtime side is read INDEPENDENTLY of canonical health (#1247 id 31):
    # the runtime-only detail pane fetches this route, and a server that
    # lives only in .mcp.json must render its actual definition instead of
    # an empty "missing canonical" shell.
    runtime_content = None
    target_definition = None
    target_error: str | None = None
    mcp_path = project_root / ".mcp.json"
    if mcp_path.is_file():
        try:
            import json

            config = json.loads(mcp_path.read_bytes().decode("utf-8", errors="replace"))
            target_definition = (config.get("mcpServers") or {}).get(name)
            if target_definition is not None:
                runtime_content = format_mcp_server_definition(target_definition)
        except Exception as exc:
            target_error = f"invalid JSON in .mcp.json: {exc}"

    if canonical_definition is None:
        status = "parse error" if canonical_content is not None else "missing canonical"
        if target_error is not None and reason is None:
            # Runtime-only request against a broken .mcp.json — the pane has
            # nothing to show on either side; say why.
            reason = sanitize_diff_reason(target_error, project_root)
    elif target_error is not None:
        status = "parse error"
        # Target-side failure: the canonical is healthy — the reason must
        # point at .mcp.json so the user doesn't chase the canonical file.
        reason = sanitize_diff_reason(target_error, project_root)
    elif target_definition is None:
        status = "missing target"
    else:
        status = "in sync" if target_definition == canonical_definition else "out of sync"

    runtime_entry: dict[str, object] = {
        "runtime": MCP_RUNTIME,
        "status": status,
        "runtime_content": runtime_content,
    }
    if reason:
        runtime_entry["reason"] = reason
    return {
        "name": name,
        "canonical_content": canonical_content,
        "canonical_path": _safe_rel(path, project_root),
        "runtimes": [runtime_entry],
    }


async def _sync_mcp_servers_core(project_root: Path) -> dict:
    """Lock-free MCP-server sync core — the caller MUST hold ``_gateway_lock``.

    Shared by the standalone route below and ``POST /context/sync-all``
    (#1278), which runs every per-type core under ONE outer lock
    acquisition — the lock is a non-reentrant ``_LoopLocalLock``, so the
    core must never acquire it itself. No ``target_scope`` parameter —
    MCP servers are single-tier by design (ADR-0016 §3 note); the
    standalone route rejects non-``project_shared`` tiers before calling.

    Offloaded to a worker thread. This docstring used to argue the opposite —
    that ``.mcp.json`` is one atomic ``os.replace`` with no cross-process file
    lock, so there was nothing to offload — and that stopped being true when
    the engine took the ``_MCP_LOCK_BUDGET_S`` sidecar lock around its
    read-merge-write. A blocking ``portalocker`` wait on the event loop freezes
    every request AND prevents this route's own ``asyncio.timeout`` from
    firing, since the expiry callback runs on the very loop that is blocked —
    the #1145 shape the skills and settings cores offload for.

    The offload creates the orphaned-worker window in exchange: a thread
    cannot be cancelled, so a timed-out request would return 503 and let the
    worker write ``.mcp.json`` afterwards. ``abandon_sync_on_exit`` closes it —
    the engine polls the flag at entry, after acquiring the lock, and once more
    just before the write (#2247). One target, one write, so unlike the
    multi-item engines there is no partial state to reason about: the sync
    either writes or it does not.

    Engine errors are raised as :class:`SyncPhaseError` — the standalone
    route's historical 422 string details plus the envelope attributes
    sync-all renders.
    """
    try:
        with abandon_sync_on_exit():
            result = await asyncio.to_thread(
                generate_all_mcp_servers, project_root, surface="web_context_mcp_servers_sync"
            )
    except McpServerParseError as exc:
        # Path-free detail at the loopback boundary (#1412): the engine message
        # embeds the resolved canonical path. This single point covers BOTH the
        # standalone sync route (``_sync_phase_error_handler`` renders
        # ``exc.detail``) and the Sync-All aggregation (``_phase_error_envelope``
        # does ``str(detail)`` with no redaction). CLI / MCP keep the full path.
        raise SyncPhaseError(422, exc.safe_message, error_kind="parse") from exc
    except McpServerPrivacyError as exc:
        raise SyncPhaseError(
            422, str(exc), error_kind="validation", reason_code="privacy_blocked"
        ) from exc
    except ProjectEntryRelinked as exc:
        # The message names the project-relative entry only, never its target.
        raise SyncPhaseError(
            409, str(exc), error_kind="validation", reason_code="project_entry_relinked"
        ) from exc
    return {
        "generated": [
            {"runtime": runtime, "name": name, "path": _safe_rel(path, project_root)}
            for runtime, name, path in result.generated
        ],
        "skipped": [
            {"runtime": runtime, "reason": reason, "reason_code": code}
            for runtime, reason, code in result.skipped
        ],
        "canonical_root": CANONICAL_MCP_SERVER_ROOT,
    }


@router.post("/context/mcp-servers/sync")
async def sync_mcp_servers(
    project_root: Path = Depends(resolve_writable_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Canonical-residency tier to fan out. Only project_shared is supported in v1.",
    ),
    body: UntargetedSyncRequest | None = None,
) -> dict:
    _reject_non_shared_write(target_scope, "Push MCP servers")
    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                return await _sync_mcp_servers_core(project_root)
    except TimeoutError:
        raise _error(
            503, "busy", "MCP server push timed out — another gateway operation may be in progress"
        )
