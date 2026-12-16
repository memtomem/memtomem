"""Project-scoped wiki install/update mutations (ADR-0008 PR-E E-3, dev tier).

The read-only wiki browser (``wiki.py``) and the override-seed mutation
(``wiki_mutations.py``) both operate on the HOST-GLOBAL wiki and use no
project-scope machinery. These two verbs are different: ``mm context install``
and ``mm context update`` READ the wiki but WRITE into a *project's*
``.memtomem/`` tree, so this router is project-scoped — it resolves the target
project via :func:`resolve_project_shared_writable_scope_root` (which carries
the sync-eligibility gate) and mounts only in the dev tier
(``_DEV_ONLY_ROUTERS``). It is the web parity of the two CLI verbs, single
asset at a time (no ``--all`` batch yet — that stays CLI-only for now).

**Fixed-message envelopes (no ``str(exc)``):** the model-layer exceptions
(``AssetNotFoundError``, ``AlreadyInstalledError``, the Gate-A
``PrivacyBlockedError`` / ``PrivacyScanReadError``, the lockfile errors) embed
absolute wiki/dest paths in their text. That is fine for the CLI, but a
host-path leak over HTTP — so every handler maps them to a fixed message,
mirroring the ``_wiki_absent`` precedent in ``_wiki_common``. The ``exc`` is
still chained via ``raise ... from exc`` for server-side tracebacks.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from memtomem.context.install import (
    AlreadyInstalledError,
    AssetNotFoundError,
    InstallResult,
    NotInstalledError,
    PinMissingError,
    PinNotAncestorError,
    ProjectRootMissingError,
    StaleInstallError,
    UncommittedAssetError,
    UpdateResult,
    install_agent,
    install_command,
    install_skill,
    update_agent,
    update_command,
    update_skill,
)
from memtomem.context._dir_swap import SwapRecoveryError
from memtomem.context.lockfile import LockfileError
from memtomem.context.privacy_scan import PrivacyScanError
from memtomem.wiki.store import WikiNotFoundError, WikiStore, WikiUnbornHeadError
from memtomem.web.routes._errors import _error
from memtomem.web.routes._locks import _gateway_lock
from memtomem.web.routes._wiki_common import (
    AssetType,
    _validate_name_or_error,
    _wiki_absent,
    _wiki_unborn,
)
from memtomem.web.routes.context_projects import resolve_project_shared_writable_scope_root

router = APIRouter(tags=["context-mutations"])

#: Engine-side lock budget forwarded to ``install_*`` / ``update_*``. It is
#: ONE budget shared across the whole ``canonical_lock_shared_budget``
#: transaction — the name-keyed canonical lock and the ``lock.json`` sidecar
#: it later acquires — not a per-lock bound. Kept below the route's
#: ``asyncio.timeout(60)`` so a contended lock makes the worker thread
#: self-abort (``_file_lock`` raises ``TimeoutError``) INSIDE the request
#: window rather than parking on the lock past it (the ``context_transfer``
#: lock-budget precedent; #1145 / the ``_file_lock`` docstring).
#:
#: It bounds the *wait*, not the work. Once the canonical lock is held the
#: install runs swap recovery, re-checks, extracts the asset tree from the
#: pinned wiki commit (``install.copy_asset_at_commit``) and upserts the
#: lockfile entry, none of it interruptible — so a request that timed out can
#: still see an asset materialize and a lockfile entry appear afterwards. The
#: window is the whole sequence, not just the upsert. Closing it needs the
#: cooperative abort the context engines poll (``context/_abandon.py``,
#: #2247), which this route has not adopted.
_INSTALL_LOCK_BUDGET_S = 30.0


def _swap_recovery_pending(asset_type: str, name: str) -> HTTPException:
    """409 for a wiki install/update blocked by an interrupted skills swap.

    Fixed, path-free detail — this module's standing contract for engine errors
    that embed absolute host paths (the ``UncommittedAssetError`` /
    ``_privacy_blocked`` arms). The engine message names two internal transient
    paths under the canonical root; the operator finds them by looking at the
    Store, and the exception is chained so the server log keeps them.

    Install and update both raise it and both translate it here, in their own
    ladders — the two are distinct boundaries with distinct engine calls, not
    one shared handler.
    """
    return _error(
        409,
        "conflict",
        f"{asset_type}/{name} has an interrupted directory swap in the Store; "
        f"it must be resolved before this artifact can be written",
        reason_code="swap_recovery_pending",
    )


# Plural asset_type (the wiki / StatusRow vocabulary used everywhere on the
# wire) → the singular-named engine wrappers. Keeping the dispatch here lets the
# path param stay a single shared ``AssetType`` Literal (FastAPI 422s anything
# else before a path join) instead of three near-identical routes per verb.
_INSTALLERS = {"skills": install_skill, "agents": install_agent, "commands": install_command}
_UPDATERS = {"skills": update_skill, "agents": update_agent, "commands": update_command}


class UpdateAssetRequest(BaseModel):
    """Body for ``POST /context/{asset_type}/{name}/update``.

    ``force`` mirrors the CLI ``--force``: overwrite a dirty dest, preserving
    each locally edited file as a ``.bak`` sibling first. Install takes no body
    (a fresh install can never clobber — it refuses if the dest already exists).

    ``force_head`` mirrors the CLI ``--force-head`` (#1689): follow a deliberate
    wiki rollback, recording a HEAD that does not descend from the recorded pin
    (moves the pin BACKWARD). Orthogonal to ``force``, which only overrides
    project-side edits — a backward move onto a dirty dest needs both.
    """

    force: bool = False
    force_head: bool = False


def _safe_rel(p: Path, project_root: Path) -> str:
    """Project-relative POSIX path for payloads; absolute fallback off-tree.

    Redefined here (not imported from ``context_skills``) so this dev-tier
    router never imports a prod router — the ``_wiki_common`` leaf precedent.
    ``.as_posix()`` keeps separators ``/`` on every platform (#1256).
    """
    try:
        return p.relative_to(project_root).as_posix()
    except ValueError:
        return p.as_posix()


def _privacy_blocked() -> Exception:
    # Fixed message, NOT ``str(exc)`` — the Gate-A block text embeds the absolute
    # wiki path of the offending file (the ``_gate_a_scan_*`` remediation hints),
    # which would leak the host's MEMTOMEM_WIKI_PATH into the HTTP envelope.
    return _error(
        422,
        "validation",
        "wiki asset blocked by the privacy scan: a secret was detected in the "
        "wiki bytes. Remove it from the wiki and retry.",
        reason_code="privacy_blocked",
    )


@router.post("/context/{asset_type}/{name}/install")
async def install_asset(
    asset_type: AssetType,
    name: str,
    project_root: Path = Depends(resolve_project_shared_writable_scope_root),
) -> dict:
    """Install a single wiki asset into the project (parity of ``mm context install``).

    Commit-true (#1643): extracts ``<type>/<name>/`` from the wiki's git
    objects at HEAD and pins that commit in ``lock.json`` — never the
    working tree, so the pin always reproduces the installed bytes. An
    asset whose wiki working tree differs from HEAD (or was never
    committed) refuses with 409 ``wiki_uncommitted``. project_shared tier
    only — the engine has no tier axis (see the pinned resolver).
    Non-destructive: an already-installed asset refuses with 409
    ``already_installed`` (use update).
    """
    _validate_name_or_error(asset_type, name)
    installer = _INSTALLERS[asset_type]

    def _run() -> InstallResult:
        # surface= attributes a Gate-A privacy block to THIS browser ingress in
        # the audit log — without it the engine default logs the block as a
        # cli_context_install event (audit misattribution). Kind-agnostic like
        # its CLI analog (one dispatcher for all three asset types), matching
        # the web_context_transfer / web_context_sync_all precedent.
        return installer(
            project_root,
            name,
            wiki=WikiStore.at_default(),
            lock_timeout=_INSTALL_LOCK_BUDGET_S,
            surface="web_context_install",
        )

    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                result = await asyncio.to_thread(_run)
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "install timed out — another gateway operation or project write may be in progress",
        )
    except WikiNotFoundError as exc:
        raise _wiki_absent(exc) from exc
    except WikiUnbornHeadError as exc:
        raise _wiki_unborn(exc) from exc
    except AssetNotFoundError as exc:
        raise _error(
            404, "missing", f"{asset_type}/{name} not found in wiki", reason_code="asset_absent"
        ) from exc
    except AlreadyInstalledError as exc:
        raise _error(
            409,
            "conflict",
            f"{asset_type}/{name} is already installed in this project; use update to refresh",
            reason_code="already_installed",
        ) from exc
    except SwapRecoveryError as exc:
        raise _swap_recovery_pending(asset_type, name) from exc
    except UncommittedAssetError as exc:
        # Fixed message, NOT ``str(exc)`` — the engine message embeds the
        # absolute wiki root (its raw-git remediation hint), which must not
        # leak into the HTTP envelope (module contract; the
        # ``_privacy_blocked`` precedent).
        raise _error(
            409,
            "conflict",
            f"{asset_type}/{name} has uncommitted changes in the wiki (install is "
            f"commit-true and records HEAD's bytes only); commit them — e.g. "
            f"`mm wiki <type> commit <name> --canonical` — and retry",
            reason_code="wiki_uncommitted",
        ) from exc
    except PrivacyScanError as exc:
        raise _privacy_blocked() from exc
    except LockfileError as exc:
        raise _error(
            409, "conflict", "project lock.json is unreadable", reason_code="lockfile_corrupt"
        ) from exc
    except ProjectRootMissingError as exc:
        # Narrow TOCTOU: the project root was deleted between dependency
        # resolution and the ``to_thread`` engine call (the engine's is_dir
        # guard). A DEDICATED exception — never a bare ``FileNotFoundError`` —
        # so a later source-walk / copy race (iter_installed_files /
        # copy_tree_atomic) is not mislabeled as a missing destination project.
        # Fixed message — no ``str(exc)`` (it embeds the absolute project path)
        # — so the router's fixed-envelope contract holds, not a default 500
        # (#1385 finding 4).
        raise _error(
            404,
            "missing",
            f"{asset_type}/{name}: destination project no longer exists",
            reason_code="project_root_missing",
        ) from exc
    return {
        "installed": True,
        "asset_type": result.asset_type,
        "name": result.name,
        "wiki_commit": result.wiki_commit,
        "installed_at": result.installed_at,
        "dest": _safe_rel(result.dest, project_root),
        "files_written": result.files_written,
        "files_removed": [_safe_rel(p, project_root) for p in result.files_removed],
    }


@router.post("/context/{asset_type}/{name}/update")
async def update_asset(
    asset_type: AssetType,
    name: str,
    body: UpdateAssetRequest | None = None,
    project_root: Path = Depends(resolve_project_shared_writable_scope_root),
) -> dict:
    """Refresh an installed wiki asset to wiki HEAD (parity of ``mm context update``).

    Commit-true (#1652): extracts the asset from the wiki's git objects at
    HEAD and pins that commit — never the working tree, so the pin always
    reproduces the refreshed bytes. An asset whose wiki working tree
    differs from HEAD refuses with 409 ``wiki_uncommitted`` (``force``
    does NOT bypass — it only overrides project-side edits). No-op when
    the lockfile pin already matches HEAD (``was_no_op=True``) — returned
    before the wiki-side gates. Refuses with 409 ``stale_install`` when
    local edits would be clobbered; the client re-POSTs
    ``{"force": true}`` to overwrite (each dirty file kept as a ``.bak``
    sibling). An asset with no lockfile entry → 404 ``not_installed``.
    Forward-only (#1685): a wiki rollback refuses with 409
    ``pin_not_ancestor``; the client re-POSTs ``{"force_head": true}`` to
    deliberately follow it backward (#1689) — the success payload then
    reports ``pin_moved_backward: true``. A lockfile entry with no usable
    pin refuses with 409 ``pin_missing`` regardless of ``force_head``.
    """
    _validate_name_or_error(asset_type, name)
    force = body.force if body is not None else False
    force_head = body.force_head if body is not None else False
    updater = _UPDATERS[asset_type]

    def _run() -> UpdateResult:
        # surface= — see install_asset._run: audit attribution of Gate-A
        # blocks to the browser ingress, not the CLI default.
        return updater(
            project_root,
            name,
            wiki=WikiStore.at_default(),
            force=force,
            force_head=force_head,
            lock_timeout=_INSTALL_LOCK_BUDGET_S,
            surface="web_context_update",
        )

    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                result = await asyncio.to_thread(_run)
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "update timed out — another gateway operation or project write may be in progress",
        )
    except WikiNotFoundError as exc:
        raise _wiki_absent(exc) from exc
    except WikiUnbornHeadError as exc:
        raise _wiki_unborn(exc) from exc
    except NotInstalledError as exc:
        raise _error(
            404,
            "missing",
            f"{asset_type}/{name} is not installed in this project; install it first",
            reason_code="not_installed",
        ) from exc
    except AssetNotFoundError as exc:
        raise _error(
            404, "missing", f"{asset_type}/{name} not found in wiki", reason_code="asset_absent"
        ) from exc
    except StaleInstallError as exc:
        raise _error(
            409,
            "conflict",
            f"{asset_type}/{name} has local edits; re-run with force to overwrite "
            "(each edited file is kept as a .bak sibling)",
            reason_code="stale_install",
        ) from exc
    except SwapRecoveryError as exc:
        raise _swap_recovery_pending(asset_type, name) from exc
    except UncommittedAssetError as exc:
        # Fixed message, NOT ``str(exc)`` — the engine message embeds the
        # absolute wiki root (its raw-git remediation hint), which must not
        # leak into the HTTP envelope (module contract; the
        # ``_privacy_blocked`` precedent). Same shape as install's arm.
        raise _error(
            409,
            "conflict",
            f"{asset_type}/{name} has uncommitted changes in the wiki (update is "
            f"commit-true and records HEAD's bytes only); commit them — e.g. "
            f"`mm wiki <type> commit <name> --canonical` — and retry",
            reason_code="wiki_uncommitted",
        ) from exc
    except PinMissingError as exc:
        # Ordered BEFORE its parent PinNotAncestorError (#1689): a lockfile
        # entry with no usable wiki_commit pin proves nothing about direction,
        # so the "diverged history / would move backward" narrative below
        # would be false remediation guidance. Not bypassed by force_head —
        # there is no pin to move backward; the remedy records a real pin.
        raise _error(
            409,
            "conflict",
            f"{asset_type}/{name}: no usable wiki_commit pin is recorded for this "
            f"asset, so the update cannot be proven forward; re-install or adopt "
            f"it to record a pin (force_head cannot bypass this)",
            reason_code="pin_missing",
        ) from exc
    except PinNotAncestorError as exc:
        # Forward-only gate (#1685): wiki HEAD does not descend from this
        # project's pin (wiki reset / force-pull), so update would move the pin
        # backward. Fixed message (the engine text names the pinned SHA only,
        # not a host path, but keep the envelope contract uniform); NOT
        # bypassed by force — for a deliberate rollback the client re-POSTs
        # with force_head: true (#1689) to follow the wiki backward.
        raise _error(
            409,
            "conflict",
            f"{asset_type}/{name}: the wiki history diverged from this project's "
            f"pin (reset or force-pull past it); update would move the pin "
            f"backward. Retry with force_head: true to deliberately follow the "
            f"rollback, or fix the wiki",
            reason_code="pin_not_ancestor",
        ) from exc
    except PrivacyScanError as exc:
        raise _privacy_blocked() from exc
    except LockfileError as exc:
        raise _error(
            409, "conflict", "project lock.json is unreadable", reason_code="lockfile_corrupt"
        ) from exc
    except ProjectRootMissingError as exc:
        # Narrow TOCTOU: the project root was deleted between dependency
        # resolution and the ``to_thread`` engine call (the engine's is_dir
        # guard). A DEDICATED exception — never a bare ``FileNotFoundError`` —
        # so a later source-walk / copy race is not mislabeled as a missing
        # destination project. Fixed message — no ``str(exc)`` (absolute path)
        # — so the router's fixed-envelope contract holds, not a default 500
        # (#1385 finding 4).
        raise _error(
            404,
            "missing",
            f"{asset_type}/{name}: destination project no longer exists",
            reason_code="project_root_missing",
        ) from exc
    return {
        "updated": True,
        "asset_type": result.asset_type,
        "name": result.name,
        "was_no_op": result.was_no_op,
        "old_wiki_commit": result.old_wiki_commit,
        "new_wiki_commit": result.new_wiki_commit,
        "installed_at": result.installed_at,
        "dest": _safe_rel(result.dest, project_root),
        "files_written": result.files_written,
        "files_removed": [_safe_rel(p, project_root) for p in result.files_removed],
        "bak_file_count": len(result.bak_files_written),
        "bak_files": [_safe_rel(p, project_root) for p in result.bak_files_written],
        "pin_moved_backward": result.pin_moved_backward,
    }
