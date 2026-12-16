"""Settings hooks sync status and conflict resolution."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from memtomem._file_access import inaccessible_path_message
from memtomem.config import TargetScope
from memtomem.context._atomic import _file_lock
from memtomem.context._abandon import sync_is_abandoned
from memtomem.context.privacy_scan import (
    PrivacyBlockedError,
    PrivacyScanError,
    format_scan_block_message,
    scan_text_content,
)
from memtomem.context.projects import compute_scope_id
from memtomem.context.settings import (
    _SETTINGS_LOCK_BUDGET_S,
    CANONICAL_SETTINGS_FILE,
    SettingsLinkError,
    _is_under_project_root,
    abandon_sync_on_exit,
    pinned_host_homes,
    resolve_scope_path,
    settings_file_mtime_ns,
    _drop_nonstring_matchers,
    _normalize_matcher,
    _rule_content_equal,
    _rule_is_memtomem_owned,
    _safe_load_json,
    _stamp_status_markers,
    _write_json,
    generate_all_settings,
    SettingsAliasError,
    check_settings_alias,
    settings_lock_paths,
    settings_write_path,
)
from memtomem.context.settings_copy import (
    AmbiguousHookSelectorError,
    HookCopyPlan,
    HookCopyResult,
    HookNotFoundError,
    apply_hook_copy,
    gate_a_scan,
    plan_hook_copy,
)
from memtomem.context.settings_doctor import (
    DuplicateTier,
    detect_duplicate_tiers,
    find_unscanned_settings_files,
)
from memtomem.web.routes._artifact_common import UntargetedSyncRequest
from memtomem.web.routes._confirm import needs_confirmation_envelope
from memtomem.web.routes._errors import _error
from memtomem.web.routes._locks import _gateway_lock
from memtomem.web.routes._sync_phase import SyncPhaseError
from memtomem.context.error_redact import (
    redact_engine_reason,
    scrub_residual_absolute_paths,
)
from memtomem.web.routes.context_gateway import sanitize_diff_reason
from memtomem.web.routes.context_projects import (
    resolve_scope_root,
    resolve_writable_scope_root,
)
from memtomem.web.routes.context_transfer import (
    _reject_ineligible_destination,
    _resolve_destination,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["settings-sync", "context-gateway"])

_MALFORMED = object()

#: Fixed, path-free 422 detail for a project_shared settings privacy block
#: (#1385 finding-1 sibling, Codex-scoped). ``PrivacyBlockedError.message`` comes
#: from ``format_scan_block_message``, which ends with the absolute canonical
#: settings path (``… remove the secret from {blocked.path} …``) — leaking the
#: host $HOME over the loopback dashboard, with no product contract requiring it
#: (unlike the transfer route's deliberate source-path hint). Keeps the
#: issue-pinned STRING-detail shape; the chained ``exc`` retains the full path
#: for server logs.
_PRIVACY_BLOCK_DETAIL = (
    "Privacy scan blocked this settings copy: a secret was detected in the hook "
    "bytes. git history is forever — no force bypass for project_shared "
    "(ADR-0011 §5). Remove the secret and retry."
)

#: Path-free 422 detail for a settings fan-out or resolve that Gate A refused
#: (#3343). The canonical ``.memtomem/settings.json`` is tracked by git, so
#: unlike the skills push there is no tier to retry into: the only remedy is
#: removing the secret from the canonical.
_SETTINGS_SYNC_PRIVACY_BLOCK_DETAIL = (
    "Privacy scan blocked this settings sync: a secret was detected in the canonical "
    ".memtomem/settings.json. It is tracked by git, so there is no force bypass at any "
    "target tier (ADR-0011 §5). Remove the secret from the canonical, then re-run the sync."
)


def _claude_target(project_root: Path, scope: str) -> Path:
    """Resolve the Claude Code settings file under *scope* (ADR-0010 §3).

    Thin wrapper over :func:`memtomem.context.settings.resolve_scope_path`
    so this module owns no path math of its own — keeps the route helper
    in lock-step with :class:`ClaudeSettingsGenerator` and the detector.
    """
    return resolve_scope_path(project_root, scope)


def _rule_label(event: str, matcher: str) -> str:
    """Human-readable label for a hook rule: ``event`` or ``event:matcher``."""
    return f"{event}:{matcher}" if matcher else event


def _rule_hash(rule: dict) -> str:
    """Stable hash for one Claude hooks rule payload."""
    payload = json.dumps(rule, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _mtime_ns(path: Path) -> str | None:
    """Return an mtime token safe for JSON clients, or ``None`` if missing."""
    return str(path.stat().st_mtime_ns) if path.is_file() else None


class _SettingsWriteRefused(Exception):
    """A rule route's write to a settings file was refused; nothing was written.

    The three outcomes a symlinked settings file adds to these routes (#3023).
    ``why`` names no host path: the route names the file by its display path
    (:func:`_refused_response`), so the link's destination, which can sit
    outside both the project and HOME, never reaches the response.
    """

    def __init__(self, reason_code: str, why: str) -> None:
        super().__init__(why)
        self.reason_code = reason_code
        self.why = why


def _link_unwritable(exc: SettingsLinkError) -> _SettingsWriteRefused:
    return _SettingsWriteRefused(
        "settings_link_unwritable",
        f"is a symbolic link that cannot be written through: {exc.why}. The link and the "
        f"file it points to were left untouched. Fix or remove the link, then retry.",
    )


def _alias_refused(exc: SettingsAliasError) -> _SettingsWriteRefused:
    return _SettingsWriteRefused("settings_link_aliases_settings", f"{exc.why}.")


def _rule_write_path(path: Path, project_root: Path, *, role: str) -> Path:
    """The file a rule route's write to *path* lands on, or a refusal.

    *path* itself, or the destination of a symlink at it, so the write keeps
    the link (#3023). *role* is what *path* is — ``"canonical"`` or a tier
    scope — and the refusals judge the role, not a reading of the path:

    * a file that lands on another settings file of the project
      (:func:`check_settings_alias`) would be edited under the wrong file's
      safeguards;
    * a project-side file (the canonical, a project tier) linked outside the
      project would make the write a host write, and these routes have no
      host-write confirmation to ask with. The user tier was a host write
      already and is written wherever its link points.
    """
    try:
        write_path = settings_write_path(path)
    except SettingsLinkError as exc:
        raise _link_unwritable(exc) from None
    try:
        check_settings_alias(path, write_path, project_root, role)
    except SettingsAliasError as exc:
        raise _alias_refused(exc) from None
    if (
        role != "user"
        and write_path != path
        and not _is_under_project_root(write_path, project_root)
    ):
        raise _SettingsWriteRefused(
            "settings_link_outside_project",
            "is a symbolic link to a file outside this project, and this action cannot "
            "ask to confirm a write there, so nothing was written. Edit the file the link "
            "points to directly, or replace the link with a regular file.",
        )
    return write_path


def _refused_response(exc: _SettingsWriteRefused, display_path: str) -> JSONResponse:
    """409 status-keyed envelope for a refused rule write, the shape the hooks
    panel routes to its ``reason`` toast (``settings-hooks-watchdog.js``)."""
    return JSONResponse(
        status_code=409,
        content={
            "status": "aborted",
            "reason": f"{display_path} {exc.why}",
            "error_kind": "conflict",
            "reason_code": exc.reason_code,
        },
    )


def _locked_cas_write(
    path: Path,
    expected_mtime_ns: int | None,
    doc: dict,
    *,
    write_path: Path | None = None,
    project_root: Path | None = None,
    role: str | None = None,
) -> tuple[bool, int | None]:
    """Commit *doc* to *path* under the cross-process sidecar ``_file_lock``,
    but only if *path*'s ``st_mtime_ns`` still equals *expected_mtime_ns*
    (captured at the route's unlocked read). Returns ``(wrote, current_mtime)``:
    ``(False, current)`` when the file changed under us (caller → 409 stale),
    ``(True, new_mtime)`` after a successful write.

    The inline rule routes (resolve / delete / promote) hold only the
    in-process ``_gateway_lock``, which serializes web writers but is invisible
    to a separate-process writer. ``generate_all_settings`` (the CLI/MCP
    settings sync) and ``apply_hook_copy`` take the per-file sidecar
    ``_file_lock`` across their read-merge-write of these SAME files; without
    participating, a lock-free ``os.replace`` here could land between such a
    writer's read and write (or vice versa) and silently drop one side's hook
    rule (#1123 B3-3 shape). Holding the lock across the recheck + write makes
    the mtime compare-and-swap atomic against every lock-respecting writer: a
    change captured at the unlocked read is detected and refused (no clobber);
    a change after our locked recheck cannot occur while we hold the lock.

    *write_path* is the file the route read: *path*, or the destination of a
    symlink at it (:func:`_rule_write_path`), which is what gets written so
    the link survives (#3023). Its sidecar is taken beside *path*'s, in the
    order every settings writer takes them (``settings_lock_paths``) and within
    one budget. Under the locks the link is read again: a link repointed since
    the route read names another file — one the mtime compare cannot tell
    apart when the two mtimes match — so that is the stale arm; a link that can
    no longer be written through, or a sidecar that cannot be opened, raises
    :class:`_SettingsWriteRefused`. Omitted, *write_path* is read here. With
    *project_root* and *role* the alias rule (:func:`check_settings_alias`) is
    applied again under the locks, since another settings file's link can be
    repointed onto this one while the route waits.

    Run via ``asyncio.to_thread`` so the bounded ``portalocker`` wait never
    stalls the event loop (the #1145 shape — mirrors ``apply_settings_sync`` /
    ``copy_hook_to_project``). That bounds the *wait* only, and a thread cannot
    be cancelled, so a route whose ``asyncio.timeout`` fired is gone while this
    is still running; the ``sync_is_abandoned`` check below is what stops the
    write from landing behind its 503 (#2247). ``expected_mtime_ns=None`` means
    the file was absent at read time (a fresh canonical create); a file
    appearing cross-process between the read and the lock is then also caught.
    """
    if write_path is None:
        try:
            write_path = settings_write_path(path)
        except SettingsLinkError as exc:
            raise _link_unwritable(exc) from None
    deadline = time.monotonic() + _SETTINGS_LOCK_BUDGET_S
    with contextlib.ExitStack() as held:
        for lock_path in settings_lock_paths((path, write_path)):
            try:
                held.enter_context(
                    _file_lock(lock_path, timeout=max(0.0, deadline - time.monotonic()))
                )
            except TimeoutError:
                raise
            except OSError as exc:
                logger.warning("settings lock %s unavailable", lock_path, exc_info=True)
                raise _SettingsWriteRefused(
                    "settings_lock_unavailable",
                    "could not be written: a lock file beside it, or beside the file its "
                    "symbolic link points to, could not be created or opened. Nothing was "
                    "written. Fix that directory, then retry.",
                ) from exc
        # Waiting for this lock is the longest this call can take, so it is
        # where a caller most plausibly gave up (#2247). One write, no legs to
        # leave half-done: checking here suppresses it entirely.
        if sync_is_abandoned():
            # Reported as the no-write arm. Nothing reads it — the only way to
            # reach here is a caller that already returned 503 — so inventing a
            # third arm for a value no one can observe buys nothing.
            return False, write_path.stat().st_mtime_ns if write_path.is_file() else None
        try:
            now = settings_write_path(path)
        except SettingsLinkError as exc:
            raise _link_unwritable(exc) from None
        # On a repoint the token reported is the file *path* names now, the one
        # a client refreshing from the 409 will read next.
        current = now.stat().st_mtime_ns if now.is_file() else None
        if now != write_path or current != expected_mtime_ns:
            return False, current
        if project_root is not None and role is not None:
            try:
                check_settings_alias(path, now, project_root, role)
            except SettingsAliasError as exc:
                raise _alias_refused(exc) from None
        write_path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(write_path, doc)
        return True, write_path.stat().st_mtime_ns


def _stale_mtime_response(current_mtime_ns: int | None) -> JSONResponse:
    """409 envelope for a compare-and-swap that lost to a concurrent writer."""
    return JSONResponse(
        status_code=409,
        content={
            "status": "aborted",
            "reason": "Target file was modified by another process. Retry.",
            "mtime_ns": (str(current_mtime_ns) if current_mtime_ns is not None else None),
            "error_kind": "conflict",
            "reason_code": "stale_mtime",
        },
    )


def _serialize_duplicate_tiers(duplicates: list[DuplicateTier]) -> list[dict]:
    """Serialize :class:`DuplicateTier` results for the JSON response.

    Per ADR-0010 §4 the Web hooks panel surfaces this list as a
    read-only banner; each row has the keys of an item in the
    ``duplicates`` list of ``mm context settings-doctor --json``.
    ``path`` is the tier's fixed location (:data:`_TIER_DISPLAY_PATHS`),
    never the file's host path (#3681); the CLI keeps the real path.
    """
    return [
        {
            "tier": dup.tier,
            "path": _TIER_DISPLAY_PATHS[dup.tier],
            "entries": [
                {
                    "event": sig.event,
                    "matcher": sig.matcher,
                    "command_preview": sig.command_shape,
                }
                for sig in dup.entries
            ],
        }
        for dup in duplicates
    ]


def _path_free_text(text: str, project_root: Path) -> str:
    """A ``reason`` passed through the MCP composition
    (``server/tools/context.py`` ``_redact_reason_unescaped``): root strip,
    ``$HOME`` collapse and secret replacement, then the residual scrub for a
    path under neither root.

    Defense in depth, not the guarantee: ``_read_settings`` produces a reason
    from a fixed vocabulary that names no path. The scrub is text matching and
    does not catch every path shape (a Windows path with doubled backslashes
    in exception text, for one), so a reason that ever carries exception text
    needs its own review."""
    return scrub_residual_absolute_paths(sanitize_diff_reason(text, project_root) or "")


#: Where each settings file lives, as the panel names it. A duplicate or
#: unscanned row's tier ``path`` is looked up here rather than derived from the
#: file's host path: ``resolve_scope_path`` places every tier at a fixed spot
#: under the project root or the home, so the tier alone names the file, and no
#: host path is read, trimmed or redacted for display. Trimming the real path by
#: text or by anchor leaked parts of it in every form tried (``~ice/…`` when the
#: frozen home is a string prefix of the live one, ``<path>'private/…`` after a
#: quote, ``alice/…`` for a home under the project root).
#: ``test_display_paths_match_resolve_scope_path`` keeps this in step. POSIX
#: separators on every platform, as the Web API's display paths use
#: (``context_gateway._safe_rel``).
_CANONICAL_DISPLAY_PATH = Path(CANONICAL_SETTINGS_FILE).as_posix()
_TIER_DISPLAY_PATHS = {
    "user": "~/.claude/settings.json",
    "project_shared": ".claude/settings.json",
    "project_local": ".claude/settings.local.json",
}


def _serialize_unscanned_settings(project_root: Path) -> list[dict]:
    """Settings files that exist but no check could read (#2644).

    The same rows, keyed the same way, as ``unscanned_settings`` in
    ``mm context settings-doctor --json``; the CLI and the MCP context
    branches report these files as warnings. Without them a tier the
    duplicate check skipped (invalid JSON, not an object, or a parent
    directory without search permission, #2476) left the panel with no
    sign that it went unchecked.
    """
    return [
        {
            "source": item.source,
            "tier": item.tier,
            "path": (
                _CANONICAL_DISPLAY_PATH if item.tier is None else _TIER_DISPLAY_PATHS[item.tier]
            ),
            "reason": _path_free_text(item.reason, project_root),
        }
        for item in find_unscanned_settings_files(project_root)
    ]


def _has_hook_rules(hooks_record: dict) -> bool:
    """True when the canonical hooks record contains at least one rule."""
    for rules in hooks_record.values():
        if not isinstance(rules, list):
            continue
        if any(isinstance(rule, dict) for rule in rules):
            return True
    return False


def _iter_hook_rules(hooks_record: dict) -> list[dict]:
    """Flatten a record-format hooks object into serializable rule rows."""
    rows: list[dict] = []
    for event, rules in hooks_record.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            continue
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            if _normalize_matcher(rule.get("matcher", "")) is None:
                # A present-but-non-string matcher is malformed (#1983). Callers
                # key these rows by ``(event, matcher)``, so emitting one raises
                # ``TypeError: unhashable type`` and 500s the whole panel. An
                # absent matcher is valid (match-all) and stays. The skip is
                # NOT silent at the wire: ``_compare_hooks`` reports every
                # skipped target rule in ``target_hooks.malformed`` via
                # :func:`_malformed_hook_rules`.
                continue
            rows.append(
                {
                    "event": event,
                    "matcher": rule.get("matcher", ""),
                    "rule_index": index,
                    "rule_hash": _rule_hash(rule),
                    "rule": rule,
                }
            )
    return rows


def _malformed_hook_rules(hooks_record: dict) -> list[dict]:
    """Rows for rules :func:`_iter_hook_rules` skips as malformed (#1983).

    Mirrors its iteration exactly so the two lists partition the record's dict
    rules. ``owned`` marks rules the next sync will prune (the merge treats the
    ownership marker as authoritative — pre-validation releases really did
    write such rules); user rules are merely invisible to hook matching and
    stay untouched.

    Both halves of the partition test validity through the shared
    :func:`~memtomem.context.settings._normalize_matcher` (#1987), so the
    "mirrors its iteration exactly" contract cannot drift on one side only.
    """
    rows: list[dict] = []
    for event, rules in hooks_record.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            continue
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            if _normalize_matcher(rule.get("matcher", "")) is not None:
                continue
            rows.append(
                {
                    "event": event,
                    "matcher_type": type(rule.get("matcher")).__name__,
                    "rule_index": index,
                    "owned": _rule_is_memtomem_owned(rule),
                }
            )
    return rows


def _load_for_compare(path: Path) -> object:
    """:func:`_safe_load_json` plus the two decoder failures it lets through.

    Nesting past the recursion limit raises ``RecursionError`` and an integer
    past the digit limit a plain ``ValueError``. Either one yields ``None``, a
    non-dict, so :func:`_compare_hooks` answers with its malformed-file
    ``error`` and the GET still reports the unscanned files (#3679).
    """
    try:
        return _safe_load_json(path, require_access=True)
    except (ValueError, RecursionError):
        return None


def _compare_hooks(
    canonical_path: Path,
    target_path: Path,
) -> dict:
    """Compare record-format hooks between canonical and target settings.

    This display/diff path still compares by ``(event, matcher)`` for the
    existing conflict UI. Rule mutation endpoints below use
    ``rule_index`` + ``rule_hash`` exact matching instead, so duplicate
    same-matcher rows are edited/deleted by identity rather than by label.
    """
    canonical_mtime = settings_file_mtime_ns(canonical_path)
    target_mtime = settings_file_mtime_ns(target_path)
    result: dict = {
        "canonical_path": str(canonical_path),
        "target_path": str(target_path),
        "canonical_mtime_ns": str(canonical_mtime) if canonical_mtime is not None else None,
        "target_mtime_ns": str(target_mtime) if target_mtime is not None else None,
        "hooks": {"synced": [], "conflicts": [], "pending": []},
        "target_hooks": {"configured": [], "target_only": [], "malformed": []},
        # Canonical-side drop warnings (#1983) — the fan-out's exact wording,
        # so the panel can show WHY a rule the user just authored is missing
        # from every bucket instead of a silent "no hooks".
        "matcher_warnings": [],
    }

    target_hooks: dict = {}
    if target_mtime is not None:
        target = _load_for_compare(target_path)
        if not isinstance(target, dict):
            result["status"] = "error"
            result["error"] = f"{target_path} is not valid JSON"
            return result

        target_hooks = target.get("hooks", {})
        if not isinstance(target_hooks, dict):
            target_hooks = {}

        configured = _iter_hook_rules(target_hooks)
        result["target_hooks"]["configured"] = configured
        result["target_hooks"]["malformed"] = _malformed_hook_rules(target_hooks)

    if canonical_mtime is None:
        result["target_hooks"]["target_only"] = result["target_hooks"]["configured"]
        result["status"] = "no_source"
        return result

    canonical = _load_for_compare(canonical_path)
    if not isinstance(canonical, dict):
        result["status"] = "error"
        result["error"] = f"{canonical_path} is not valid JSON"
        return result

    canonical_hooks: dict = canonical.get("hooks", {})
    if not isinstance(canonical_hooks, dict):
        result["status"] = "error"
        result["error"] = "hooks must be a record (object), not an array"
        return result

    # Drop malformed rules before anything indexes them, exactly as the
    # fan-out does (#1983) — this view must agree with what a sync would
    # actually write, and several passes below key canonical rules by matcher
    # straight off this record. Keep the warnings: discarding them here is how
    # the panel showed "no hooks" for a canonical whose only rule was dropped.
    cleaned, matcher_warnings = _drop_nonstring_matchers({"hooks": canonical_hooks})
    canonical_hooks = cleaned["hooks"]
    result["matcher_warnings"] = matcher_warnings

    # Stamp the ownership marker (ADR-0019) so the canonical rules compared
    # here match what ``generate_all_settings`` actually writes to the Claude
    # target — otherwise a synced (already-stamped) target rule would mismatch
    # the raw canonical and surface as a false conflict (issue #1110).
    canonical_hooks = _stamp_status_markers({"hooks": canonical_hooks})["hooks"]

    canonical_index: dict[tuple[str, str], list[dict]] = {}
    for row in _iter_hook_rules(canonical_hooks):
        canonical_index.setdefault((row["event"], row["matcher"]), []).append(row["rule"])

    result["target_hooks"]["target_only"] = [
        row
        for row in result["target_hooks"]["configured"]
        if (row["event"], row["matcher"]) not in canonical_index
    ]

    if not _has_hook_rules(canonical_hooks):
        # Canonical emits no hooks. A sync still prunes any memtomem-owned
        # target rule (ADR-0019), so surface that as out_of_sync; only when the
        # target has none of memtomem's rules is there genuinely nothing to do.
        # A bare ownership check matches the merge: it prunes an owned rule
        # whose matcher is malformed too — pre-validation releases really did
        # write such rules (#1983) — so counting one here is an out_of_sync the
        # next sync clears.
        owned_in_target = any(
            _rule_is_memtomem_owned(rule)
            for rules in target_hooks.values()
            if isinstance(rules, list)
            for rule in rules
            if isinstance(rule, dict)
        )
        result["status"] = "out_of_sync" if owned_in_target else "no_hooks"
        return result

    if not target_path.is_file():
        # All canonical rules are pending
        for event, rules in canonical_hooks.items():
            if not isinstance(rules, list):
                continue
            for rule in rules:
                if isinstance(rule, dict):
                    matcher = rule.get("matcher", "")
                    result["hooks"]["pending"].append(
                        {"event": event, "matcher": matcher, "rule": rule}
                    )
        result["status"] = "out_of_sync" if result["hooks"]["pending"] else "in_sync"
        return result

    # Split the target rows (which carry their original ``rule_index`` +
    # ``rule_hash`` via ``_iter_hook_rules``) by (event, matcher), preserving
    # multiplicity. Claude Code allows the same matcher (or no matcher) to
    # appear more than once under one event, so collapsing to a single
    # dict-of-rule lets a byte-identical canonical contribution mismatch the
    # *second* user rule and surface as a false-positive conflict (mirrors the
    # merge-side fix in PR #844). Keeping the full rows lets each conflict carry
    # a stable identity for the resolve endpoint (issue #1112).
    configured_rows: list[dict] = result["target_hooks"]["configured"]
    owned_by_matcher: dict[tuple[str, str], list[dict]] = {}
    user_rows_by_matcher: dict[tuple[str, str], list[dict]] = {}
    for row in configured_rows:
        key = (row["event"], row["matcher"])
        if _rule_is_memtomem_owned(row["rule"]):
            owned_by_matcher.setdefault(key, []).append(row["rule"])
        else:
            user_rows_by_matcher.setdefault(key, []).append(row)
    consumed_owned: dict[tuple[str, str], int] = {}

    # A user row that is byte-equal to *some* canonical rule under the same
    # matcher is already in sync and must never be offered as a replacement
    # target. Everything else is conflict-eligible; we hand those out FIFO so
    # the Nth colliding canonical rule pairs with a *distinct* Nth user row —
    # this is what lets the resolve endpoint update the Nth duplicate instead
    # of always rewriting the first (issue #1112).
    canonical_by_matcher: dict[tuple[str, str], list[dict]] = {}
    for event, rules in canonical_hooks.items():
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if isinstance(rule, dict):
                canonical_by_matcher.setdefault((event, rule.get("matcher", "")), []).append(rule)
    conflict_user_rows: dict[tuple[str, str], list[dict]] = {
        key: [
            row
            for row in rows
            if not any(
                _rule_content_equal(row["rule"], c) for c in canonical_by_matcher.get(key, [])
            )
        ]
        for key, rows in user_rows_by_matcher.items()
    }
    consumed_conflict: dict[tuple[str, str], int] = {}

    # Mirror _merge_hooks_record's resolution so the GET diff classifies rules
    # exactly as a sync would (ADR-0019). Each memtomem-owned target rule under
    # a matcher is one in-place "managed update" slot, consumed FIFO before
    # falling back to the user-wins conflict / append logic. Comparing against
    # the *specific* owned rule being consumed — not any same-matcher rule —
    # keeps the diff and the merge in agreement even when a user rule happens to
    # equal canonical while a stale owned rule still needs replacing (Codex r2).
    for event, rules in canonical_hooks.items():
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            matcher = rule.get("matcher", "")
            key = (event, matcher)

            owned_slots = owned_by_matcher.get(key, [])
            used = consumed_owned.get(key, 0)
            if used < len(owned_slots):
                # Replaces an existing memtomem-owned rule in place: synced if
                # byte-equal (ignoring the marker), else a pending managed
                # update — never a user conflict (issue #1110).
                consumed_owned[key] = used + 1
                bucket = "synced" if _rule_content_equal(owned_slots[used], rule) else "pending"
                result["hooks"][bucket].append({"event": event, "matcher": matcher, "rule": rule})
                continue

            # Owned slots exhausted → mirror _merge_hooks_record's Pass 2: a
            # canonical rule byte-equal to a user rule is synced; one with *no*
            # same-matcher user rule is appended (pending); otherwise the user
            # rule wins and we surface a conflict the user can manually accept.
            user_rows = user_rows_by_matcher.get(key, [])
            if any(_rule_content_equal(r["rule"], rule) for r in user_rows):
                result["hooks"]["synced"].append({"event": event, "matcher": matcher, "rule": rule})
                continue
            if not user_rows:
                # Merge only appends when nothing under the matcher belongs to
                # the user — that is the sole "will be added" case.
                result["hooks"]["pending"].append(
                    {"event": event, "matcher": matcher, "rule": rule}
                )
                continue

            # A conflict. Pair it with a *distinct* conflict-eligible user row
            # (FIFO) and stamp both identities so the resolve endpoint replaces
            # the *exact* row with the *exact* proposed rule — the Nth conflict
            # updates the Nth row (issue #1112). ``proposed`` is the
            # marker-stamped canonical rule so ``proposed_hash`` matches what
            # resolve re-derives. When more colliding canonical rules share a
            # matcher than there are distinct user rows, the overflow stays a
            # conflict (merge would also warn, never append) bound to the
            # representative row; there is only one slot to replace, and
            # resolve's ``rule_hash`` guard turns the second attempt on it into
            # a refresh-and-retry rather than a silent double-write.
            eligible = conflict_user_rows.get(key, [])
            taken = consumed_conflict.get(key, 0)
            if taken < len(eligible):
                partner = eligible[taken]
                consumed_conflict[key] = taken + 1
            else:
                partner = eligible[-1] if eligible else user_rows[0]
            result["hooks"]["conflicts"].append(
                {
                    "event": event,
                    "matcher": matcher,
                    "existing": partner["rule"],
                    "proposed": rule,
                    "target_rule_index": partner["rule_index"],
                    "target_rule_hash": partner["rule_hash"],
                    "proposed_hash": _rule_hash(rule),
                }
            )

    # Any memtomem-owned target slot a canonical rule did NOT consume will be
    # pruned by the next sync (ADR-0019) — whether the whole (event, matcher) is
    # gone from canonical, or canonical simply emits fewer rules under it than
    # the target currently holds. Those removals put the status out_of_sync even
    # when there is nothing to add. Plain user hooks are never counted.
    pending_removals = sum(
        max(0, len(owned) - consumed_owned.get(key, 0)) for key, owned in owned_by_matcher.items()
    )
    # Owned rules skipped by ``_iter_hook_rules`` as malformed never make it
    # into ``owned_by_matcher``, but the merge prunes them all the same
    # (#1983) — without counting them the panel says in_sync while the next
    # sync rewrites the target.
    pending_removals += sum(1 for row in result["target_hooks"]["malformed"] if row["owned"])

    if result["hooks"]["conflicts"]:
        result["status"] = "conflicts"
    elif result["hooks"]["pending"] or pending_removals:
        result["status"] = "out_of_sync"
    else:
        result["status"] = "in_sync"

    return result


def _settings_access_error(exc: PermissionError, project_root: Path) -> SyncPhaseError:
    reason = sanitize_diff_reason(inaccessible_path_message(exc.filename), project_root)
    message = scrub_residual_absolute_paths(reason or "Path is not accessible")
    return SyncPhaseError(
        403, {"error_kind": "permission", "message": message}, error_kind="permission"
    )


@router.get("/settings-sync")
@router.get("/context/settings")
async def get_settings_sync(
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Claude Code settings tier to compare against.",
    ),
) -> dict:
    """Return structured settings sync status with conflict details."""
    # Every tier is stat'ed, read and parsed, so a tier on a slow mount would
    # hold the event loop for the whole report (#3680). The report only reads:
    # it owes neither ``pinned_host_homes`` nor ``abandon_sync_on_exit``, both
    # of which guard a worker's late *write* (#2211, #2218), and a fresh pin
    # would add a ``$KIMI_CODE_HOME`` expansion this Claude-only report never
    # made before.
    try:
        return await asyncio.to_thread(_settings_sync_report, project_root, target_scope)
    except PermissionError as exc:
        raise _settings_access_error(exc, project_root) from exc


def _settings_sync_report(project_root: Path, target_scope: TargetScope) -> dict:
    """Body of :func:`get_settings_sync`, run in a worker thread."""
    canonical_path = project_root / CANONICAL_SETTINGS_FILE
    target_path = _claude_target(project_root, target_scope)
    payload = _compare_hooks(canonical_path, target_path)
    # ``_compare_hooks`` builds its malformed-JSON ``error`` from the absolute
    # canonical/target path and echoes both paths as fields (#1550 sweep) —
    # sanitize at the wire boundary so the comparer keeps full paths for any
    # future non-wire caller. The which-file information survives: the
    # root-stripped/$HOME-collapsed remainder still names the file, and the
    # hooks panel uses ``target_path`` for display only (the rule-action POSTs
    # round-trip mtime tokens and rule identity, never these paths).
    if payload.get("error"):
        payload["error"] = sanitize_diff_reason(payload["error"], project_root)
    payload["canonical_path"] = sanitize_diff_reason(payload["canonical_path"], project_root)
    payload["target_path"] = sanitize_diff_reason(payload["target_path"], project_root)
    # Surface the active scope so the Web UI can render a scope-accurate
    # target label (issue #962). Without this the panel falls back to a
    # hardcoded "User-scope target:" that lies when the scope is
    # project_shared or project_local.
    payload["target_scope"] = target_scope
    payload["duplicate_tier_warnings"] = _serialize_duplicate_tiers(
        detect_duplicate_tiers(project_root, active_scope=target_scope)
    )
    # GET only: the panel paints its banners from this response, and every
    # successful POST reloads it. The POST body is also the ``settings`` row of
    # ``/context/sync-all*``, whose wire shape this report does not widen.
    payload["unscanned_settings"] = _serialize_unscanned_settings(project_root)
    return payload


class ApplySettingsSyncRequest(UntargetedSyncRequest):
    """Body for ``POST /settings-sync``.

    ``allow_host_writes`` mirrors :func:`generate_all_settings`. The default
    (``False``) makes the route refuse writes outside the project root so a
    UI built on top must surface the host paths and re-post with the flag
    set to true after the user confirms — the same gate the CLI confirms
    interactively.
    """

    allow_host_writes: bool = False


async def _sync_settings_core(
    project_root: Path,
    target_scope: TargetScope,
    *,
    allow_host_writes: bool = False,
) -> dict:
    """Lock-free settings sync core — the caller MUST hold ``_gateway_lock``.

    Shared by the standalone route below and ``POST /context/sync-all``
    (#1278), which runs every per-type core under ONE outer lock
    acquisition — the lock is a non-reentrant ``_LoopLocalLock``, so the
    core must never acquire it itself.

    Duplicate-tier detection runs BEFORE the merge so the warning
    reflects pre-write state (ADR-0010 §4: the warning fires in the
    user's actual workflow, not behind a separate command). It stats,
    reads and parses the other tiers, so it runs in a worker thread too
    (#3781). That is a hand-off of its own, awaited before the merge is
    dispatched: a caller that gives up during the scan dispatches no
    merge at all.

    ``generate_all_settings`` takes a per-target ``portalocker``
    lock (#1123 B3-3). Run it in a worker thread: a cross-process
    holder of ``.settings.json.lock`` would otherwise block this
    synchronous call ON the event loop thread, stalling every
    request AND preventing the caller's ``asyncio.timeout``
    from firing (its callback is scheduled on the blocked loop).
    The lock waits share a single whole-call budget
    (``_SETTINGS_LOCK_BUDGET_S``, below every caller's timeout, across
    all runtime targets, not per target), so a target that cannot get
    its lock self-aborts with an ``aborted`` status instead of waiting
    past the timeout (#1145 review).

    That budget bounds lock *contention only*, and ``asyncio.to_thread``
    cannot cancel a thread, so the worker outlives a timed-out request.
    Two things limit what that worker can do. ``abandon_sync_on_exit``
    sets an abort flag when this block exits abnormally, which the worker
    polls between targets and again just before each write, so every
    target still short of its last check comes back ``aborted`` rather
    than mutating the user's settings behind a failed response (#2218).
    The abort is cooperative, not transactional: the flag is read at
    points, not enforced continuously, so the one target already past its
    last check writes anyway, and targets written earlier stay written.
    ``pinned_host_homes`` covers exactly that residue by keeping it in the
    homes *this* request resolved rather than whichever ``$HOME`` is
    current when it lands (#2211).

    Refusals stay in-band by design: host-target generators report a
    ``needs_confirmation`` *result row* instead of raising (the
    ``_confirm.py`` hold-out). The one exception is a Gate A block of the
    canonical before any target is written (#3343): it is translated here,
    not in the route, to a path-free ``SyncPhaseError`` with
    ``reason_code="privacy_blocked"`` so ``/context/sync-all`` and
    ``/context/sync-all-projects``, which call this core directly, report a
    422 phase rather than an unclassified 500.
    """
    # Pin the host homes before the hand-offs, and keep duplicate detection
    # inside the same pin so the warning and the write agree on one set of
    # paths. ``asyncio.to_thread`` copies this context into the worker, so a
    # worker orphaned by the caller's timeout still writes to the homes this
    # request resolved rather than to whatever ``$HOME`` says once it lands
    # (#2211) — and, leaving abnormally, hands that worker the abort flag
    # that stops it writing at all (#2218).
    try:
        with pinned_host_homes(), abandon_sync_on_exit():
            duplicates = await asyncio.to_thread(
                detect_duplicate_tiers, project_root, active_scope=target_scope
            )
            results = await asyncio.to_thread(
                generate_all_settings,
                project_root,
                scope=target_scope,
                allow_host_writes=allow_host_writes,
                surface="web_context_settings_sync",
            )
    except PermissionError as exc:
        raise _settings_access_error(exc, project_root) from exc
    except PrivacyScanError as exc:
        # ``exc.message`` names only the relative canonical path, but the fixed
        # string keeps this route on the path-free privacy-422 convention.
        raise SyncPhaseError(
            422,
            _SETTINGS_SYNC_PRIVACY_BLOCK_DETAIL,
            error_kind="validation",
            reason_code="privacy_blocked",
        ) from exc
    # Settings reasons embed absolute ``canonical_path`` / ``target_path``
    # values (context/settings.py f-strings), and the ok-row target is an
    # absolute path ($HOME-anchored for user scope) — the settings axis of the
    # #1412 reason sweep (#1550). Same treatment as the MCP twin
    # (``server/tools/context.py`` settings loops); warnings are label/event
    # prose, no paths. The needs_confirmation host-path disclosure contract
    # survives the collapse: the confirm modal shows ``~/.claude/...`` and the
    # re-POST carries only ``allow_host_writes``, never the path.
    out: list[dict] = []
    for name, r in results.items():
        out.append(
            {
                "name": name,
                "status": r.status,
                "reason": sanitize_diff_reason(r.reason, project_root),
                "warnings": r.warnings,
                "target": (sanitize_diff_reason(str(r.target), project_root) if r.target else None),
                "reason_code": r.reason_code,
            }
        )
    return {
        "results": out,
        "duplicate_tier_warnings": _serialize_duplicate_tiers(duplicates),
    }


@router.post("/settings-sync")
@router.post("/context/settings/sync")
async def apply_settings_sync(
    body: ApplySettingsSyncRequest | None = None,
    project_root: Path = Depends(resolve_writable_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Claude Code settings tier to write.",
    ),
) -> dict:
    """Run the full settings merge (generate_all_settings).

    Default ``allow_host_writes=False`` returns ``needs_confirmation`` for
    any generator whose target lives outside the project root. The UI is
    expected to display those targets and re-post with
    ``{"allow_host_writes": true}`` once the user has confirmed.
    """
    allow_host_writes = body.allow_host_writes if body else False
    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                return await _sync_settings_core(
                    project_root, target_scope, allow_host_writes=allow_host_writes
                )
    except TimeoutError:
        # Honest about what the timeout does and does not undo: the worker
        # thread cannot be cancelled, so the abort is cooperative — it stops
        # the targets that had not reached their write, and a write already
        # underway finishes (#2218).
        raise _error(
            503,
            "busy",
            "Settings sync timed out — another gateway operation may be in progress. Most "
            "targets were aborted unwritten, but one may have been too far "
            "along to stop, and any written before the timeout stay written. "
            "Re-run the sync to see the current state.",
        )


class ResolveRequest(BaseModel):
    event: str
    matcher: str = ""
    action: str = "use_proposed"
    # Exact-rule identity (issue #1112). When the client sends these, the
    # endpoint replaces the *specific* target row (``rule_index`` + ``rule_hash``)
    # with the *specific* proposed canonical rule (``proposed_hash``), so
    # duplicate same-matcher conflict rows resolve deterministically — the Nth
    # displayed conflict updates the Nth row. Omitting them falls back to
    # best-effort first-match by (event, matcher): old label-only clients keep
    # working and the single-conflict case is unaffected, at the cost of the
    # historical "first row wins" ambiguity when a matcher is duplicated.
    rule_index: int | None = None
    rule_hash: str | None = None
    proposed_hash: str | None = None


@router.post("/settings-sync/resolve")
@router.post("/context/settings/resolve")
async def resolve_conflict(
    body: ResolveRequest,
    project_root: Path = Depends(resolve_writable_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Claude Code settings tier to update.",
    ),
) -> Any:
    """Resolve a single hook conflict by replacing the target's rule."""
    if body.action != "use_proposed":
        raise _error(400, "validation", f"Unknown action: {body.action}")

    # Rule identity (issue #1112) is all-or-nothing: ``rule_index`` +
    # ``rule_hash`` pin the exact target row and ``proposed_hash`` pins the
    # exact canonical rule. A partial set would mix an exact target row with a
    # first-match proposed rule and could write the wrong rule when a matcher
    # is duplicated, so reject it rather than silently mis-resolve. With none
    # set we fall back to the legacy label-only first-match for both sides.
    identity = (body.rule_index, body.rule_hash, body.proposed_hash)
    if any(v is not None for v in identity) and not all(v is not None for v in identity):
        raise _error(
            400,
            "validation",
            (
                "Partial rule identity: send rule_index, rule_hash, and "
                "proposed_hash together, or none for label-only resolve."
            ),
        )

    label = _rule_label(body.event, body.matcher)

    canonical_path = project_root / CANONICAL_SETTINGS_FILE
    target_path = _claude_target(project_root, target_scope)

    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                # Read canonical rule
                if not canonical_path.is_file():
                    raise _error(404, "missing", "Canonical source does not exist")
                canonical = _safe_load_json(canonical_path)
                if not isinstance(canonical, dict):
                    raise _error(422, "parse", "Canonical source is not valid JSON")

                # Resolve the proposed canonical rule. Each candidate is
                # marker-stamped (ADR-0019) so the rule we write matches what
                # ``generate_all_settings`` would write — a later re-sync then
                # recognizes it as memtomem-owned and updates it instead of
                # re-flagging it as a conflict (issue #1110). When the client
                # sends ``proposed_hash`` (issue #1112) we pick the *exact*
                # canonical rule whose stamped hash the GET diff published,
                # which is the same hash the diff computed over stamped
                # canonical; otherwise we keep the first-match-by-matcher
                # behavior for old label-only clients.
                proposed = None
                # Shape guards mirroring the target side below (and the promote
                # route): array-form hooks / a non-list event value in valid
                # JSON escaped as an AttributeError 500 while the GET diff
                # reports a structured error (#1247 id 51). ``create=True``
                # only inserts into the local dict — this path never writes
                # the canonical file, so a missing ``hooks`` key stays the
                # legacy "rule not found" 404, not a 422.
                canonical_hooks = _hooks_record(canonical, label="Canonical", create=True)
                canonical_event_rules = canonical_hooks.get(body.event, [])
                if not isinstance(canonical_event_rules, list):
                    raise _error(422, "validation", "Canonical hook event is not a list")
                for rule in canonical_event_rules:
                    if not (isinstance(rule, dict) and rule.get("matcher", "") == body.matcher):
                        continue
                    stamped = _stamp_status_markers({"hooks": {body.event: [rule]}})["hooks"][
                        body.event
                    ][0]
                    if body.proposed_hash is None:
                        proposed = stamped
                        break
                    if _rule_hash(stamped) == body.proposed_hash:
                        proposed = stamped
                        break
                if proposed is None:
                    detail = (
                        f"Proposed rule for '{label}' not found in canonical source"
                        if body.proposed_hash is not None
                        else f"Rule '{label}' not in canonical source"
                    )
                    raise _error(404, "missing", detail)

                # Gate A (ADR-0011 §5, #3343): this route writes a canonical
                # rule into the runtime target — what the fan-out does, which
                # refuses a blocked canonical — so without a scan here it would
                # be the way around that refusal. Scan the exact fragment
                # written, event key included, as promote does. Before the
                # target is read, so a refused resolve reports 422 ahead of a
                # missing target (404) or a stale one (409).
                proposed_fragment = json.dumps(
                    {body.event: [proposed]},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                proposed_scan = scan_text_content(
                    proposed_fragment,
                    source_path=canonical_path,
                    surface="web_settings_rule_resolve",
                    scope="project_shared",
                    project_root=project_root,
                )
                if proposed_scan.decision in ("blocked", "blocked_project_shared"):
                    raise SyncPhaseError(
                        422,
                        _SETTINGS_SYNC_PRIVACY_BLOCK_DETAIL,
                        error_kind="validation",
                        reason_code="privacy_blocked",
                    )

                # The file the write will land on, settled before it is read:
                # the target, or the destination of a symlink at it (#3023).
                try:
                    target_file = _rule_write_path(target_path, project_root, role=target_scope)
                except _SettingsWriteRefused as exc:
                    return _refused_response(exc, _TIER_DISPLAY_PATHS[target_scope])

                # Read target + mtime guard. ``st_mtime_ns`` matches
                # ``hot_reload.py`` precision and detects sub-second writes
                # that ``st_mtime`` (float seconds) misses.
                if not target_file.is_file():
                    raise _error(404, "missing", "Target settings file does not exist")

                mtime_ns = target_file.stat().st_mtime_ns
                target = _safe_load_json(target_file)
                if not isinstance(target, dict):
                    raise _error(422, "parse", "Target settings is not valid JSON")

                target_hooks: dict = target.get("hooks", {})
                if not isinstance(target_hooks, dict):
                    raise _error(422, "validation", "Target hooks is not a record")

                rules = target_hooks.get(body.event, [])
                if not isinstance(rules, list):
                    raise _error(422, "validation", "Target hook event is not a list")

                # Replace the rule in place. With identity (issue #1112) the Nth
                # duplicate resolves deterministically: address the exact row by
                # ``rule_index`` and verify ``rule_hash`` so a row that moved or
                # changed under us is rejected (stale → aborted, not a silent
                # mis-resolve). Without identity, keep the historical
                # first-match-by-matcher behavior.
                if body.rule_index is not None and body.rule_hash is not None:
                    candidate = (
                        rules[body.rule_index] if 0 <= body.rule_index < len(rules) else None
                    )
                    if (
                        not isinstance(candidate, dict)
                        or candidate.get("matcher", "") != body.matcher
                        or _rule_hash(candidate) != body.rule_hash
                    ):
                        return JSONResponse(
                            status_code=409,
                            content={
                                "status": "aborted",
                                "reason": "Target rule changed. Refresh and retry.",
                                # The file this resolve read: the configured
                                # link may no longer name one (#3023).
                                "mtime_ns": _mtime_ns(target_file),
                                "error_kind": "conflict",
                                "reason_code": "stale_rule",
                            },
                        )
                    rules[body.rule_index] = proposed
                else:
                    replaced = False
                    for i, rule in enumerate(rules):
                        if isinstance(rule, dict) and rule.get("matcher", "") == body.matcher:
                            rules[i] = proposed
                            replaced = True
                            break
                    if not replaced:
                        raise _error(404, "missing", f"Rule '{label}' not found in target")

                target_hooks[body.event] = rules
                target["hooks"] = target_hooks
                # Commit under the cross-process sidecar lock with an mtime
                # compare-and-swap (``mtime_ns`` captured at the read above).
                # The in-process ``_gateway_lock`` does not serialize a separate
                # ``mm context sync`` writing this same file: a cross-process
                # write landing after our read is detected here and refused
                # (409) — HTTP 409 with the Skills/Commands/Agents stale-write
                # envelope shape (#1229). Offloaded so the portalocker wait
                # never stalls the event loop (#1145), and scoped so a worker
                # this request can no longer wait for stops before it writes
                # (#2247). No ``pinned_host_homes``: ``target_path`` was
                # resolved on the loop above, so the worker follows no ``$HOME``.
                try:
                    with abandon_sync_on_exit():
                        wrote, current_mtime_ns = await asyncio.to_thread(
                            _locked_cas_write,
                            target_path,
                            mtime_ns,
                            target,
                            write_path=target_file,
                            project_root=project_root,
                            role=target_scope,
                        )
                except _SettingsWriteRefused as exc:
                    return _refused_response(exc, _TIER_DISPLAY_PATHS[target_scope])
                if not wrote:
                    return _stale_mtime_response(current_mtime_ns)
                return {
                    "status": "ok",
                    "reason": f"Rule '{label}' replaced with memtomem's version",
                }
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "Resolve timed out — another gateway operation or settings write may be in progress",
        )


class RuleActionRequest(BaseModel):
    event: str
    matcher: str = ""
    rule_index: int
    rule_hash: str
    target_mtime_ns: str | None = None
    canonical_mtime_ns: str | None = None
    confirm_private_to_shared: bool = False


def _freshness_envelope(
    *,
    reason: str,
    target_path: Path,
    canonical_path: Path,
) -> dict:
    return {
        "status": "aborted",
        "reason": reason,
        "target_mtime_ns": _mtime_ns(target_path),
        "canonical_mtime_ns": _mtime_ns(canonical_path),
        "error_kind": "conflict",
        "reason_code": "stale_mtime",
    }


def _ok_envelope(
    *,
    reason: str,
    target_path: Path,
    canonical_path: Path,
    extra: dict[str, Any] | None = None,
) -> dict:
    payload = {
        "status": "ok",
        "reason": reason,
        "target_mtime_ns": _mtime_ns(target_path),
        "canonical_mtime_ns": _mtime_ns(canonical_path),
    }
    if extra:
        payload.update(extra)
    return payload


def _load_settings_record(path: Path, *, label: str) -> dict:
    data = _safe_load_json(path)
    if not isinstance(data, dict):
        raise _error(422, "parse", f"{label} settings is not valid JSON")
    return data


def _hooks_record(settings: dict, *, label: str, create: bool = False) -> dict:
    hooks = settings.get("hooks")
    if hooks is None and create:
        hooks = {}
        settings["hooks"] = hooks
    if not isinstance(hooks, dict):
        raise _error(422, "validation", f"{label} hooks is not a record")
    return hooks


def _target_rule_for_action(
    target: dict,
    body: RuleActionRequest,
    *,
    target_path: Path,
    canonical_path: Path,
) -> tuple[list, dict] | dict:
    target_hooks = _hooks_record(target, label="Target")
    rules = target_hooks.get(body.event, [])
    if not isinstance(rules, list):
        raise _error(422, "validation", "Target hook event is not a list")
    stale = _freshness_envelope(
        reason="Target rule changed. Refresh and retry.",
        target_path=target_path,
        canonical_path=canonical_path,
    )
    if body.rule_index < 0 or body.rule_index >= len(rules):
        return stale
    rule = rules[body.rule_index]
    if not isinstance(rule, dict):
        return stale
    if rule.get("matcher", "") != body.matcher or _rule_hash(rule) != body.rule_hash:
        return stale
    return rules, rule


def _check_rule_action_freshness(
    body: RuleActionRequest,
    *,
    target_path: Path,
    canonical_path: Path,
    check_canonical: bool = True,
) -> dict | None:
    target_mtime = _mtime_ns(target_path)
    canonical_mtime = _mtime_ns(canonical_path)
    if body.target_mtime_ns != target_mtime:
        return _freshness_envelope(
            reason="Target settings file was modified by another process. Refresh and retry.",
            target_path=target_path,
            canonical_path=canonical_path,
        )
    if check_canonical and body.canonical_mtime_ns != canonical_mtime:
        return _freshness_envelope(
            reason="Canonical settings file was modified by another process. Refresh and retry.",
            target_path=target_path,
            canonical_path=canonical_path,
        )
    return None


@router.post("/settings-sync/rules/delete")
@router.post("/context/settings/rules/delete")
async def delete_target_rule(
    body: RuleActionRequest,
    project_root: Path = Depends(resolve_writable_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Claude Code settings tier to update.",
    ),
) -> Any:
    """Delete one exact rule from the selected target settings file."""
    canonical_path = project_root / CANONICAL_SETTINGS_FILE
    target_path = _claude_target(project_root, target_scope)

    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                # The file the write will land on, settled before it is read
                # (#3023): a link that cannot be written through is a refusal,
                # not a missing file.
                try:
                    target_file = _rule_write_path(target_path, project_root, role=target_scope)
                except _SettingsWriteRefused as exc:
                    return _refused_response(exc, _TIER_DISPLAY_PATHS[target_scope])
                if not target_file.is_file():
                    raise _error(404, "missing", "Target settings file does not exist")
                # Against the file this delete writes, the one just settled.
                stale = _check_rule_action_freshness(
                    body,
                    target_path=target_file,
                    canonical_path=canonical_path,
                    check_canonical=False,
                )
                if stale:
                    return JSONResponse(status_code=409, content=stale)
                # mtime baseline for the locked compare-and-swap below, captured
                # at this read (the freshness check above compares the CLIENT's
                # mtime, not ours).
                target_mtime_ns = target_file.stat().st_mtime_ns
                target = _load_settings_record(target_file, label="Target")
                match = _target_rule_for_action(
                    target,
                    body,
                    target_path=target_path,
                    canonical_path=canonical_path,
                )
                if isinstance(match, dict):
                    return JSONResponse(status_code=409, content=match)
                rules, _rule = match
                del rules[body.rule_index]
                target_hooks = _hooks_record(target, label="Target")
                if rules:
                    target_hooks[body.event] = rules
                else:
                    target_hooks.pop(body.event, None)
                target["hooks"] = target_hooks
                # Cross-process sidecar lock + mtime CAS: a concurrent
                # ``mm context sync`` writing this target between our read and
                # write must not be silently clobbered (the in-process
                # ``_gateway_lock`` can't see it). Scoped so a worker outliving
                # this request's timeout stops before writing (#2247);
                # ``target_path`` is loop-resolved, so no home pin is needed.
                try:
                    with abandon_sync_on_exit():
                        wrote, current_mtime_ns = await asyncio.to_thread(
                            _locked_cas_write,
                            target_path,
                            target_mtime_ns,
                            target,
                            write_path=target_file,
                            project_root=project_root,
                            role=target_scope,
                        )
                except _SettingsWriteRefused as exc:
                    return _refused_response(exc, _TIER_DISPLAY_PATHS[target_scope])
                if not wrote:
                    return _stale_mtime_response(current_mtime_ns)
                return _ok_envelope(
                    reason=f"Rule '{_rule_label(body.event, body.matcher)}' deleted from target",
                    target_path=target_path,
                    canonical_path=canonical_path,
                )
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "Delete timed out — another gateway operation or settings write may be in progress",
        )


@router.post("/settings-sync/rules/promote")
@router.post("/context/settings/rules/promote")
async def promote_target_rule(
    body: RuleActionRequest,
    project_root: Path = Depends(resolve_scope_root),
    target_scope: TargetScope = Query(
        "project_shared",
        description="Claude Code settings tier to read from.",
    ),
) -> Any:
    """Promote one exact target rule into the canonical settings file."""
    canonical_path = project_root / CANONICAL_SETTINGS_FILE
    target_path = _claude_target(project_root, target_scope)
    label = _rule_label(body.event, body.matcher)

    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                if not target_path.is_file():
                    raise _error(404, "missing", "Target settings file does not exist")
                # The canonical file the promote will write, settled before the
                # client's freshness token is checked against it and before the
                # consent round-trip, so a doomed promote never asks for one:
                # the canonical, or the destination of a symlink at it (#3023).
                try:
                    canonical_file = _rule_write_path(
                        canonical_path, project_root, role="canonical"
                    )
                except _SettingsWriteRefused as exc:
                    return _refused_response(exc, _CANONICAL_DISPLAY_PATH)
                stale = _check_rule_action_freshness(
                    body, target_path=target_path, canonical_path=canonical_file
                )
                if stale:
                    return JSONResponse(status_code=409, content=stale)

                target = _load_settings_record(target_path, label="Target")
                match = _target_rule_for_action(
                    target,
                    body,
                    target_path=target_path,
                    canonical_path=canonical_path,
                )
                if isinstance(match, dict):
                    return JSONResponse(status_code=409, content=match)
                _rules, rule = match

                # Gate A (ADR-0011 §5, #1247): the canonical
                # .memtomem/settings.json is git-tracked project_shared. Scan
                # the EXACT fragment the append would write — {event: [rule]}
                # — because body.event is a free string that lands as a JSON
                # key (a secret-shaped event key must block too, not just a
                # secret in the rule body). Scope is hardcoded
                # project_shared: the route's target_scope is the tier being
                # READ from; using it would skip-warn private tiers, the
                # exact case this gate exists for. Placed before the consent
                # gate so a doomed promote never completes a
                # needs_confirmation round-trip.
                fragment = json.dumps(
                    {body.event: [rule]},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                fragment_scan = scan_text_content(
                    fragment,
                    source_path=target_path,
                    surface="web_settings_rule_promote",
                    scope="project_shared",
                    project_root=project_root,
                )
                if fragment_scan.decision in ("blocked", "blocked_project_shared"):
                    # The remediation hint names the file holding the secret —
                    # display-sanitized (#1550): the root-stripped/$HOME-collapsed
                    # form still points at the exact file, without echoing the
                    # absolute host path over the wire. (The rest of the Gate A
                    # message uses ``blocked.path.name`` — already path-free.)
                    raise HTTPException(
                        422,
                        format_scan_block_message(
                            fragment_scan,
                            scope="project_shared",
                            kind="hook rule",
                            artifact_name=label,
                            remediation_hint=(
                                f"Remove the secret from the hook rule in "
                                f"{sanitize_diff_reason(str(target_path), project_root)}, "
                                f"or keep the rule in your private tier."
                            ),
                        ),
                    )

                if target_scope in ("user", "project_local") and not body.confirm_private_to_shared:
                    return {
                        "status": "needs_confirmation",
                        "reason": (
                            "Promoting a private target hook writes it to shared canonical "
                            ".memtomem/settings.json. Confirm to continue."
                        ),
                        "target_scope": target_scope,
                        "target_mtime_ns": _mtime_ns(target_path),
                        "canonical_mtime_ns": _mtime_ns(canonical_path),
                    }

                # mtime baseline for the locked compare-and-swap below (``None``
                # when the canonical does not exist yet — a fresh create the CAS
                # still guards against a cross-process file appearing).
                canonical_mtime_ns = (
                    canonical_file.stat().st_mtime_ns if canonical_file.is_file() else None
                )
                if canonical_file.is_file():
                    canonical = _load_settings_record(canonical_file, label="Canonical")
                else:
                    canonical = {}
                canonical_hooks = _hooks_record(canonical, label="Canonical", create=True)
                event_rules = canonical_hooks.get(body.event, [])
                if not isinstance(event_rules, list):
                    raise _error(422, "validation", "Canonical hook event is not a list")

                same_matcher = [
                    existing
                    for existing in event_rules
                    if isinstance(existing, dict) and existing.get("matcher", "") == body.matcher
                ]
                if any(_rule_hash(existing) == body.rule_hash for existing in same_matcher):
                    return _ok_envelope(
                        reason=f"Rule '{label}' already exists in canonical",
                        target_path=target_path,
                        canonical_path=canonical_path,
                        extra={"idempotent": True},
                    )
                if same_matcher:
                    return {
                        "status": "conflict",
                        "reason": f"Canonical already has a different rule for '{label}'",
                        "existing": same_matcher,
                        "proposed": rule,
                        "target_mtime_ns": _mtime_ns(target_path),
                        "canonical_mtime_ns": _mtime_ns(canonical_path),
                    }

                event_rules.append(rule)
                canonical_hooks[body.event] = event_rules
                canonical["hooks"] = canonical_hooks
                # Cross-process sidecar lock + mtime CAS on the CANONICAL file:
                # ``apply_hook_copy`` (a separate-process ``mm context`` hook
                # copy) does a locked read-merge-write of this same canonical,
                # so a lock-free write here could drop its appended rule. The
                # CAS (baseline captured at the canonical read above) refuses
                # rather than clobber. Scoped so a worker outliving this
                # request's timeout stops before writing (#2247);
                # ``canonical_path`` is loop-resolved, so no home pin is needed.
                try:
                    with abandon_sync_on_exit():
                        wrote, current_mtime_ns = await asyncio.to_thread(
                            _locked_cas_write,
                            canonical_path,
                            canonical_mtime_ns,
                            canonical,
                            write_path=canonical_file,
                            project_root=project_root,
                            role="canonical",
                        )
                except _SettingsWriteRefused as exc:
                    return _refused_response(exc, _CANONICAL_DISPLAY_PATH)
                if not wrote:
                    return _stale_mtime_response(current_mtime_ns)
                return _ok_envelope(
                    reason=f"Rule '{label}' promoted to canonical",
                    target_path=target_path,
                    canonical_path=canonical_path,
                )
    except TimeoutError:
        raise _error(
            503,
            "busy",
            "Promote timed out — another gateway operation or settings write may be in progress",
        )


# ── cross-project per-hook copy (#1281, campaign #1270 A-11) ─────────


class HookCopyRequest(BaseModel):
    """Body for ``POST /context/settings/hooks/copy``.

    ``to_project_scope_id`` is REQUIRED — the web surface restricts
    destinations to the registered discovery set (the A-5 contract; the
    typed-path consent valve is CLI-only), and a same-project copy is the
    settings-migrate/sync routes' job, refused by the engine.
    """

    event: str
    matcher: str = ""
    hook_command: str | None = None
    to_project_scope_id: str
    to_target_scope: TargetScope = "project_shared"
    confirm_project_shared: bool = False
    allow_host_writes: bool = False


def _serialize_hook_copy_plan(plan: HookCopyPlan) -> dict[str, Any]:
    """Wire shape for the plan half (nested under ``plan`` in envelopes).

    ``dst_project_scope_id`` mirrors the transfer route's field the UI
    uses for one-click follow-up sync.
    """
    return {
        "event": plan.signature.event,
        "matcher": plan.signature.matcher,
        "command_preview": plan.signature.command_shape,
        "src_project_root": str(plan.src_project_root),
        "dst_project_root": str(plan.dst_project_root),
        "dst_project_scope_id": compute_scope_id(plan.dst_project_root),
        "dst_scope": plan.dst_scope,
        "dst_canonical": str(plan.dst_canonical_path),
        "dst_target": str(plan.dst_target_path),
        "canonical": {"state": plan.canonical_state, "reason": plan.canonical_reason},
        "target": {"state": plan.target_state, "reason": plan.target_reason},
    }


def _sanitize_transfer_message(message: str, *roots: Path) -> str:
    """Display-sanitize a free-text engine message that straddles two projects.

    ``sanitize_diff_reason`` takes ONE root; a hook copy spans a source and a
    destination project, which is exactly the multi-root generalization
    :func:`~memtomem.context.error_redact.redact_engine_reason` documents. Used
    for the engine's raw warning/error strings — the structured
    ``src_project_root`` / ``dst_canonical`` / ``dst_target`` fields keep their
    absolute form on purpose (the UI addresses files by them).

    Two postures, one route: structured path FIELDS are contract, free-text
    MESSAGES are sanitized. Messages are the surface that can carry a path
    under neither root, or secret-shaped content, straight from a settings
    file the caller never chose (#1412/#1550 sweep class; the malformed-matcher
    message added in #1987 names the offending file).
    """
    return redact_engine_reason(message, *roots) or ""


def _serialize_hook_copy_result(result: HookCopyResult) -> dict[str, Any]:
    payload = _serialize_hook_copy_plan(result.plan)
    payload["canonical"] = {
        **payload["canonical"],
        "written": result.canonical_written,
        "already": result.canonical_already,
    }
    payload["target"] = {
        **payload["target"],
        "written": result.target_written,
        "already": result.target_already,
    }
    payload["warnings"] = [
        _sanitize_transfer_message(w, result.plan.src_project_root, result.plan.dst_project_root)
        for w in result.warnings
    ]
    payload["needs_sync"] = result.needs_sync
    payload["sync_command"] = result.sync_command
    return payload


@router.post("/context/settings/hooks/copy")
async def copy_hook_to_project(
    body: HookCopyRequest,
    request: Request,
    project_root: Path = Depends(resolve_scope_root),
    dry_run: bool = Query(
        False,
        description=(
            "Preview the copy without touching disk: returns the plan "
            "(status='plan') regardless of confirmation flags."
        ),
    ),
) -> dict:
    """Copy one canonical-matched hook entry into another project.

    Web face of :func:`memtomem.context.settings_copy.apply_hook_copy`
    (the CLI sibling is ``mm context settings-copy``). Source = the
    ``?project_scope_id=`` project's canonical settings (server cwd when
    omitted); destination = ``body.to_project_scope_id`` (registered
    projects only) at ``body.to_target_scope``.

    Contracts:

    - **Error envelope** — object details (ADR-0023 §10 vocabulary);
      the privacy block stays the issue-pinned 422 STRING detail.
    - **Gate A before consent** (``promote_target_rule`` precedent): a
      doomed copy never completes a ``needs_confirmation`` round-trip.
      The scan always runs — the destination canonical is git-tracked
      for every tier.
    - **Pending-write-keyed gates** (the #1263 no-op-never-prompts
      contract), sequential round-trips when both apply:
      ``confirm_project_shared`` whenever a git-tracked write is pending
      (the canonical leg always is one), then ``allow_host_writes`` with
      ``host_targets`` when the user-tier file would be written.
    - **Status vocabulary** matches the CLI ``--json``: ``plan`` /
      ``needs_confirmation`` / ``noop`` / ``ok`` / ``conflicts`` (any
      apply warning — conflict skips, drift aborts — is ``conflicts``;
      per-leg detail rides the ``canonical`` / ``target`` objects).
    """
    dst_root, dst_scope_rec = _resolve_destination(
        request, body.to_project_scope_id, project_root, None
    )
    # The canonical leg writes the destination PROJECT for every tier, so
    # eligibility is evaluated as a project-tier destination — the
    # helper's user-tier exemption covers artifact host writes, which
    # have no project-side leg (N/A here).
    _reject_ineligible_destination(dst_scope_rec, "project_shared")
    if not (dst_root / ".memtomem").is_dir():
        # Named by scope id, not by root (#2489) — same text as the transfer
        # route's ``no_memtomem_store``.
        raise HTTPException(
            status_code=409,
            detail={
                "error_kind": "conflict",
                "reason_code": "no_memtomem_store",
                "message": (
                    f"destination project {body.to_project_scope_id!r} has no .memtomem/ "
                    "store. Initialize it first: run `mm context init` in that project's "
                    "directory."
                ),
                "project_scope_id": body.to_project_scope_id,
            },
        )

    try:
        plan = plan_hook_copy(
            project_root,
            event=body.event,
            matcher=body.matcher,
            hook_command=body.hook_command,
            dst_project_root=dst_root,
            dst_scope=body.to_target_scope,
        )
    except HookNotFoundError as exc:
        # The engine names the source canonical by its absolute path.
        raise _error(
            404, "missing", _sanitize_transfer_message(str(exc), project_root, dst_root)
        ) from exc
    except SettingsLinkError as exc:
        # A destination file is a symbolic link that cannot be written through
        # (#3023). The message names the configured path only — under the
        # destination root or HOME, both stripped here — never the link's
        # destination.
        raise _error(
            409,
            "conflict",
            _sanitize_transfer_message(str(exc), project_root, dst_root),
            reason_code="settings_link_unwritable",
        ) from exc
    except SettingsAliasError as exc:
        # A destination leg is another settings file of that project through a
        # symbolic link (#3023); same envelope as the rule routes' refusal.
        raise _error(
            409,
            "conflict",
            _sanitize_transfer_message(str(exc), project_root, dst_root),
            reason_code="settings_link_aliases_settings",
        ) from exc
    except (AmbiguousHookSelectorError, ValueError) as exc:
        raise _error(
            400, "validation", _sanitize_transfer_message(str(exc), project_root, dst_root)
        ) from exc

    if dry_run:
        return {"status": "plan", **_serialize_hook_copy_plan(plan)}

    # Gate A before the consent round-trip — and before the no-op check:
    # an already-at-target re-POST of secret-bearing content still 422s,
    # matching the promote route's scan-first ordering.
    try:
        gate_a_scan(plan, "web_context_settings_hook_copy")
    except PrivacyBlockedError as exc:
        raise HTTPException(422, _PRIVACY_BLOCK_DETAIL) from exc

    git_tracked_write = plan.pending_canonical_write or (
        plan.pending_target_write and body.to_target_scope == "project_shared"
    )
    if git_tracked_write and not body.confirm_project_shared:
        tier_note = (
            " and its project_shared settings tier"
            if body.to_target_scope == "project_shared"
            else ""
        )
        return needs_confirmation_envelope(
            f"This will copy the hook into the destination project's "
            f"git-tracked files (the canonical .memtomem/settings.json"
            f"{tier_note}). Re-POST with confirm_project_shared=true after "
            f"confirming with the user.",
            confirm="confirm_project_shared",
            plan=_serialize_hook_copy_plan(plan),
        )
    # ADR-0011 §5 Gate B consent (#2306). Mirrors ``git_tracked_write``
    # exactly — it fires for a user/project_local destination too, because
    # the canonical settings file is git-tracked in every tier. The
    # host-write gate below and the copy itself can still refuse.
    if git_tracked_write:
        from memtomem import privacy

        privacy.emit_project_shared_confirmation(
            surface="web_context_settings_hook_copy",
            mechanism="request",
            action="copy",
            audit_context={"event": body.event, "dst_scope": body.to_target_scope},
        )
    # Host writes are judged on where each pending write lands (#3023): the
    # user tier, unless linked into the destination project, and a project-tier
    # file or canonical linked outside it. The engine refuses any host write it
    # finds pending under its locks that is not among the ones confirmed here.
    host_writes = plan.host_write_paths
    if host_writes and not body.allow_host_writes:
        return needs_confirmation_envelope(
            "This copy writes files outside the destination project (the user tier, or "
            "a settings file linked outside it). Re-POST with allow_host_writes=true "
            "after confirming with the user.",
            confirm="allow_host_writes",
            host_targets=[str(path) for path in host_writes],
            plan=_serialize_hook_copy_plan(plan),
        )

    try:
        async with asyncio.timeout(60):
            async with _gateway_lock:
                # Worker thread: the engine takes cross-process sidecar
                # locks (canonical + tier pair) with its own 30s budget
                # (< 60s), so a cross-process holder cannot park the worker
                # past this window. That bounds the *wait* only — a thread
                # cannot be cancelled — so what stops the worker writing
                # behind the 503 is the abort flag it polls before its first
                # write (#2247). Its two writes are one transaction, so it
                # can only stop before them, never between; both landing
                # despite a timeout is the intended outcome, not a leak. No
                # home pin: ``plan`` carries paths resolved on the loop.
                with abandon_sync_on_exit():
                    result = await asyncio.to_thread(
                        apply_hook_copy,
                        plan,
                        surface="web_context_settings_hook_copy",
                        approved_host_paths=frozenset(host_writes.values()),
                    )
    except TimeoutError:
        # Honest about what the timeout does and does not undo (the
        # ``apply_settings_sync`` wording, adapted): the worker cannot be
        # cancelled, so the abort is cooperative. Unlike the sync it is
        # all-or-nothing — the copy is one transaction, stopped before its
        # first write or finished — so there is no partial state to warn about,
        # only an unknown one.
        raise _error(
            503,
            "busy",
            "Copy timed out — another sync or settings write may be in progress. "
            "The copy was either abandoned unwritten or completed in full; "
            "re-run it to see which.",
        )
    except PrivacyBlockedError as exc:
        raise HTTPException(422, _PRIVACY_BLOCK_DETAIL) from exc

    status = "noop" if plan.is_noop else ("conflicts" if result.warnings else "ok")
    return {"status": status, **_serialize_hook_copy_result(result)}
