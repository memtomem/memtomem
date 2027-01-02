"""Shared error-envelope constructors for the context gateway (B-1 #1284).

This module is a leaf on purpose (the ``_sync_phase.py`` precedent): it owns
the ADR-0023 §10 object-detail envelope constructor ``_error`` plus the
exception classifier / message redactor it relies on, and imports nothing
from the ``web.routes`` package. ``context_transfer`` used to own ``_error``
while ``context_gateway`` owned the classifier/redactor, which forced
``context_gateway`` to hand-roll its tier-gate envelope inline to dodge a
circular import (``context_transfer`` already imports ``context_gateway``).
Pulling all three into this leaf lets every surface — gateway, transfer,
sync-all, settings-sync, and the retrofitted per-type routes — import one
envelope constructor with no cycle.

The wire shape (FastAPI nests the ``detail`` under ``{"detail": {...}}``)::

    {"error_kind": <vocabulary>, "message": <str>, **extra}

``error_kind`` vocabulary = the classifier four (``parse`` / ``permission`` /
``missing`` / ``internal``) plus the HTTP-semantic kinds ``validation`` /
``conflict`` / ``busy``. ``extra`` carries optional keys such as
``reason_code`` and ``project_scope_id``. The one deliberate exception to the
object envelope is the privacy 422 block, which keeps a *string* detail
(issue-pinned) and therefore never routes through ``_error``.

Being the leaf, this module also holds the fixed, path-free *string* details
that more than one route surface must phrase identically (the privacy blocks
above, ``NAMESPACE_LOOKUP_UNAVAILABLE_DETAIL`` below). Anything shared by two
routes belongs here rather than in whichever route module happened to need it
first, where the second copy is what drifts.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from memtomem.privacy import scan_with_escape_views as _privacy_scan

try:
    import tomllib
except ImportError:  # pragma: no cover — py<3.11 fallback, repo targets py312
    tomllib = None  # type: ignore[assignment]

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover — PyYAML may be absent on minimal installs
    yaml = None  # type: ignore[assignment]

_HOME = str(Path.home())
_ERROR_MESSAGE_LIMIT = 200
_SECRET_REDACTED_MARKER = "<redacted: secret-shape>"

#: Fixed, path-free 422 details for a ``project_shared`` privacy block (#1385
#: finding 1). The engine messages embed an absolute, ``.resolve()``'d host
#: path — the sync remediation ends with ``… remove the secret from
#: {blocked.path} …`` (``privacy_scan.py``) and the import Gate A block with
#: ``… remove the secret from {src} …`` (``_gate_a.py``). Over the loopback
#: dashboard that leaks ``$HOME`` and the OS username. The web cores raise
#: THESE fixed strings (the privacy 422 keeps a *string* detail, issue-pinned)
#: and chain the original exception (``raise … from exc``) so the full path
#: survives only in the server-side traceback. Mirrors the path-free
#: ``context_mutations._privacy_blocked()`` precedent.
PRIVACY_BLOCK_DETAIL = (
    "Privacy scan blocked this push: a secret was detected in the canonical bytes. "
    "git history is forever — project_shared has no force bypass (ADR-0011 §5). "
    "Remove the secret, or migrate the artifact to a writable tier (project_local), "
    "then re-run the push."
)
#: The pull-side twin. Deliberately offers NO tier retry (#1869): every web
#: import route rejects ``project_local`` (no runtime fan-out, ADR-0011 §3) and
#: the ``user`` tier reads its runtime sources from ``$HOME`` rather than this
#: project, so neither one re-attempts the copy that was blocked. Contrast
#: ``PRIVACY_BLOCK_DETAIL`` above, where ``project_local`` IS a valid canonical
#: destination — that is the push direction, a different question.
PRIVACY_BLOCK_IMPORT_DETAIL = (
    "Privacy scan blocked this pull: a secret was detected in the source bytes. "
    "git history is forever — project_shared has no force bypass (ADR-0011 §5). "
    "Remove the secret from the source first."
)


#: Fixed 503 body for a namespace lookup the chunk store could not answer
#: (#2005 follow-up). Lives in this leaf rather than in one route module so
#: the surfaces that share it — ``POST /api/index``, the namespace preview,
#: the chunk-edit path, and ``POST /api/add`` — describe one condition one
#: way instead of drifting into four. Path-free on purpose: the target is
#: caller-supplied and the response is not the place to reflect it back.
#:
#: The "nothing was changed" clause is a claim about the *caller's* state, so
#: only a surface that can keep it may use this string: the engine resolves
#: namespaces before any write (``_index_path_inner``; since #2018 the SSE
#: index stream shares that prepass, so an escaping lookup failure there
#: also means a zero-write run), the preview is read-only, the chunk edit
#: uses it only when the failure came before its write or the rollback
#: reported the file restored (#4033), and ``/api/add`` resolves before
#: appending. A surface that cannot keep it does not borrow it — ``/api/reindex``
#: (earlier roots really were indexed) says so in its own words. There is
#: deliberately no app-wide handler that would hand this promise to a route
#: that cannot keep it.
NAMESPACE_LOOKUP_UNAVAILABLE_DETAIL = (
    "Could not determine the stored namespace for one or more files; nothing "
    "was changed. Retry once the chunk store is reachable."
)

MEMORY_FILE_LOCKED_DETAIL = "Memory file is locked by another writer; try again."

#: A chunk edit refused because its span holds no cross-process lock (#2346).
#:
#: The source's directory was gone when the lock was taken, so the span runs
#: on the in-process guard alone — enough for a row-level delete, not enough
#: to rewrite a file another process may have recreated in the meantime.
#: Phrased as a state the operator can act on rather than as a lock detail,
#: and 409 rather than 503: the condition does not clear on its own the way a
#: held sidecar does.
DEGRADED_SOURCE_EDIT_DETAIL = (
    "The chunk's source directory has been removed, so its file could not be "
    "locked and nothing was changed. Restore the directory (or reindex) and "
    "retry."
)

#: A chunk write refused because the source changed under it mid-span (#2367).
#:
#: The span's lock binds cooperating memtomem writers, never an external ``rm``
#: / ``mv`` / editor saving via rename. Writing anyway would recreate a file
#: somebody deleted, or splice a replacement at the removed file's line
#: numbers, so the write refuses and says which of the two it met.
#:
#: 409 rather than 503, and for the same reason as the sibling above: retrying
#: does not clear the condition, because the file the request was about is not
#: there any more. Path-free — the caller supplied the chunk id, not the path,
#: and the loopback dashboard is not the place to reflect ``$HOME`` back.
SOURCE_REMOVED_DURING_WRITE_DETAIL = (
    "The chunk's source file was removed by another process while the request "
    "ran; nothing was written and the file was not recreated. Refresh — the "
    "entry no longer exists on disk."
)
#: The replacement twin. Deliberately distinct from the removal above: the file
#: is *there*, so "refresh, it is gone" would be wrong advice, and the operator
#: needs to know that a different file now stands where the chunk's line
#: numbers came from.
SOURCE_REPLACED_DURING_WRITE_DETAIL = (
    "The chunk's source file was replaced by another process while the request "
    "ran; the replacement was left exactly as found and nothing was written. "
    "Reindex the source and retry."
)

#: A chunk edit whose write landed, whose re-index could not read the stored
#: namespace, and whose rollback did not put the pre-image back (#4033). One
#: per restore outcome, worded as the MCP twin words them
#: (``server/tools/memory_crud._rollback_error``): each says what is on disk
#: now, because only a restore leaves the state "nothing was changed"
#: describes. Path-free, like the siblings above.
#:
#: ``failed``: the restore raised, or refused a file with more than one
#: hard-linked name (#3985). 500 — a retry is not the remedy.
EDIT_ROLLBACK_FAILED_DETAIL = (
    "The edit was written, but re-indexing it failed and the rollback failed too, "
    "so the chunk's source file may still hold the edit. Check the file and the "
    "server log before retrying."
)
#: ``source_replaced``: another file answers to the path now, and the rollback
#: left it as found. Says nothing about whether the edit is in it: another
#: writer may have copied it there. 409, as for the replacement sibling above.
EDIT_SOURCE_REPLACED_AFTER_WRITE_DETAIL = (
    "The edit was written, but re-indexing it failed and the chunk's source file "
    "was replaced by another process while the request ran; the rollback left the "
    "replacement exactly as found. Check it and reindex the source before retrying."
)
#: ``source_removed``: the rollback found no file at the path, and recreated
#: none. When it went is not known — during the re-index or after — only that
#: it was gone when the rollback looked. A moved file may hold the edit, so
#: this is not "nothing was changed"; and what a retry answers depends on how
#: the index kept the chunk, so it predicts nothing. 503, the status this
#: condition had before.
EDIT_SOURCE_REMOVED_AFTER_WRITE_DETAIL = (
    "The edit was written, but re-indexing it failed and the chunk's source file "
    "was missing when the rollback ran (removed or moved by another process); it "
    "was not recreated. If it was moved, the moved file may hold the edit."
)
#: ``restored_unverified``: the pre-image was written back, but file identity
#: was unavailable (``st_ino == 0``), so whether the path still held the
#: edited file could not be verified (#4057). A move-and-replace leaves the
#: edit in the moved file and overwrites the replacement, so this must not
#: say "nothing was changed". 503, as for ``source_removed`` above.
EDIT_ROLLBACK_UNVERIFIED_DETAIL = (
    "The edit was written, re-indexing it failed, and the rollback wrote the "
    "pre-image back, but file identity was unavailable so which file was "
    "restored could not be verified. If another process replaced the file, the "
    "moved file may still hold the edit."
)
#: Re-indexing the edit met a held writer (#4648), and the file and its index
#: rows are both confirmed to be back. The rollback's index pass can store the
#: restored lines under a new chunk ID.
EDIT_WRITER_BUSY_ROLLED_BACK_DETAIL = (
    "Another write was still in progress, so the edit was rolled back. "
    "Refresh before saving again, since the chunk's ID may have changed."
)
#: The same, where the rollback's index pass did not confirm the rows.
EDIT_INDEX_UNCONFIRMED_DETAIL = (
    "Another write was still in progress, so the edit was rolled back. The source "
    "file was restored, but the index may be out of date. Reindex the source before "
    "retrying."
)


def _classify_exception(exc: BaseException) -> str:
    """Map an exception to one of {parse, permission, missing, internal}.

    Order matters: ``PermissionError`` and ``FileNotFoundError`` are both
    ``OSError`` subclasses, so they must be checked before bare ``OSError``.
    Generic ``OSError`` is ``internal`` rather than ``permission``/``missing``
    because ``errno`` may be ``EIO``/``EMFILE``/``ELOOP`` etc.
    """
    if isinstance(exc, PermissionError):
        return "permission"
    if isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return "missing"
    if isinstance(exc, ModuleNotFoundError):
        return "missing"
    if isinstance(exc, UnicodeDecodeError):
        return "parse"
    if isinstance(exc, json.JSONDecodeError):
        return "parse"
    if tomllib is not None and isinstance(exc, tomllib.TOMLDecodeError):
        return "parse"
    if yaml is not None and isinstance(exc, yaml.YAMLError):
        return "parse"
    return "internal"


def _redact_message(message: str) -> str:
    """Collapse ``$HOME`` → ``~``, drop secret-shape messages, then truncate.

    The ``internal`` classification is a catch-all for unexpected
    exceptions, so ``str(exc)`` may incidentally contain provider tokens,
    PEM headers, or ``api_key=...`` fragments pulled from a config parse
    or a third-party library's error. Truncation alone leaves the first
    200 chars verbatim, which is not enough at this trust boundary.

    We reuse the LTM secret-class scanner from ``memtomem.privacy``. If
    *any* hit is detected, the whole message is replaced with a fixed
    marker. Span-splicing was considered and rejected: several patterns
    (notably ``api_key=...``) match the assignment anchor only, so the
    secret *value* would survive a span splice. Whole-message replace
    matches the convention already established in
    ``privacy._sanitize_audit_value``. The ``error_kind`` field still
    tells the operator which category the failure fell into.
    """
    redacted = _scan_secrets(message.replace(_HOME, "~") if _HOME else message)
    if len(redacted) > _ERROR_MESSAGE_LIMIT:
        redacted = redacted[:_ERROR_MESSAGE_LIMIT]
    return redacted


def _scan_secrets(message: str) -> str:
    """*message*, or the fixed marker when the secret-class scanner hits anywhere in it.

    The secret half of :func:`_redact_message` without the 200-character cut,
    for text the caller composed itself and needs whole — a path-free
    ``safe_message`` whose last clause would otherwise be cut, or a log line.
    Whole-message replace for the same reason given there.

    The scan reads the message and up to two copies with JSON-style escapes
    resolved (:func:`~memtomem.privacy.escape_views`); a pattern that matches
    in any of them replaces the message (#3570).
    """
    if _privacy_scan(message):
        return _SECRET_REDACTED_MARKER
    return message


def _error(status_code: int, error_kind: str, message: str, **extra: Any) -> HTTPException:
    """Object-envelope ``HTTPException`` (ADR-0023 §10 / B-1 #1284 shape)."""
    return HTTPException(
        status_code=status_code,
        detail={"error_kind": error_kind, "message": message, **extra},
    )


INDEX_BLOCKED = "index_blocked"


def index_blocked_http(
    message: str,
    *,
    hits: int | None = None,
    held: bool | None = None,
    written: bool = False,
    file: str | None = None,
) -> HTTPException:
    """409 for a memory write whose result the indexer may not store.

    A detail of its own, not ``redaction_blocked``: the SPA answers that one by
    offering ``force_unsafe`` and resending, which is wrong here — the refused
    content is not the caller's (or the write already landed, ``written``), and
    resending would append the entry a second time.
    """
    return HTTPException(
        status_code=409,
        detail={
            "detail": INDEX_BLOCKED,
            "message": message,
            "hits": hits,
            "held": held,
            "written": written,
            # The bare name: this body is echoed to the browser, and host paths
            # stay out of web responses.
            "file": file,
        },
    )


def privacy_index_blocked_http(exc: Any, op: str) -> HTTPException:
    """:func:`index_blocked_http` for an indexing ``PrivacyRejection``."""
    outcome = exc.mutation_outcome or "not_written"
    return index_blocked_http(
        exc.mutation_detail(op, outcome=outcome, surface="web"),
        hits=exc.hit_count,
        held=exc.held,
        # Whether this write's bytes may still be in the file.
        written=outcome in ("appended", "not_rolled_back"),
        file=exc.path.name,
    )
