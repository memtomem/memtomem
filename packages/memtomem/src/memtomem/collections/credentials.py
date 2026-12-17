"""OS-owned secret storage. Never select third-party or plaintext keyring backends."""

from __future__ import annotations

import json
import logging
import sys
from contextlib import ExitStack, contextmanager

from memtomem._lock_errors import LOCK_CALL_ERRORS_WIDE
from memtomem._runtime_paths import ensure_runtime_dir
from memtomem.collections.common import CollectionError, is_bearer_token
from memtomem.collections.native_store import ForeignCredentialError
from memtomem.context._atomic import _file_lock

logger = logging.getLogger(__name__)

_SERVICE = "memtomem.live-collections"
_LOCK_TIMEOUT_S = 15.0


def _backend():
    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform == "win32":
            from memtomem.collections.native_store import WindowsVault

            try:
                return WindowsVault()
            except (ImportError, OSError, AttributeError):
                raise CollectionError(
                    "keyring_unavailable",
                    "pywin32 is missing; reinstall memtomem to use Windows Credential Manager.",
                ) from None
        elif sys.platform.startswith("linux"):
            from keyring.backends.SecretService import Keyring
        else:
            raise ImportError
        return Keyring()
    except ImportError:
        raise CollectionError(
            "keyring_unavailable",
            "Install memtomem[collections] and enable the OS credential store.",
        ) from None


def _operation(method: str, collection: str, *args: str):
    backend = _backend()
    try:
        return getattr(backend, method)(f"{_SERVICE}.{collection}", collection, *args)
    except ForeignCredentialError:
        # Retrying or unlocking cannot fix this, and a user-name mismatch does not say who
        # created the entry, so the message neither names it nor says to delete it.
        raise CollectionError(
            "credential_conflict",
            "The OS credential store already holds an entry in this collection's slot that "
            "is owned by a different user name, so memtomem will not overwrite it. Check who "
            f"owns it in Windows Credential Manager (its target starts with {_SERVICE}) and "
            "resolve the conflict, then reconnect.",
        ) from None
    except Exception:
        raise CollectionError(
            "keyring_unavailable", "The OS credential store is unavailable or locked."
        ) from None


def check_available(collection: str) -> None:
    _operation("get_password", collection)


def load(collection: str) -> dict | None:
    record = load_held(collection)
    if record is not None:
        return record
    # keyring's macOS backend replaces an item by deleting it and adding the new one, so a
    # miss may be a replacement in progress. Writers hold the lock across that gap.
    with change_lock(collection):
        return load_held(collection)


def load_held(collection: str) -> dict | None:
    """Read the stored credential once, without taking ``change_lock``.

    Only for code that already holds ``change_lock`` (the lock is not re-entrant) and
    for ``load``'s first read, which takes the lock itself before trusting a miss.
    """
    raw = _operation("get_password", collection)
    if raw is None:
        return None
    try:
        record = json.loads(raw)
        if isinstance(record, dict) and is_bearer_token(record.get("access_token")):
            return record
    except ValueError:
        pass
    raise CollectionError(
        "reauth_required", "Reconnect this collection with mm collection connect."
    )


def clear_legacy(collection: str) -> None:
    """Remove a copy of the credential that an earlier version left, where the store has one.

    Call it under ``change_lock`` before spending a rotating token: the write that follows
    removes the copy too, and a failure there would store nothing new.
    """
    if getattr(_backend(), "clear_legacy", None) is not None:
        _operation("clear_legacy", collection)


def save(collection: str, record: dict) -> None:
    # keyring's macOS backend deletes the item before adding the new one, so a failed
    # add can erase a working connection. Put the previous value back only when the
    # failed write left nothing, so a store that kept it is not written a second time.
    previous = _operation("get_password", collection)
    try:
        _operation("set_password", collection, json.dumps(record))
    except CollectionError:
        if previous is not None:
            try:
                if _operation("get_password", collection) is None:
                    _operation("set_password", collection, previous)
            except CollectionError:
                pass
        raise


@contextmanager
def change_lock(collection: str):
    # Coordinate rotating refresh tokens, reconnect and disconnect across the CLI and MCP.
    # Only acquiring the lock is mapped here; errors from the caller's body pass through.
    finished = False
    try:
        with ExitStack() as held:
            try:
                path = ensure_runtime_dir() / f"collection-{collection}.lock"
                held.enter_context(_file_lock(path, timeout=_LOCK_TIMEOUT_S))
            except OSError as exc:
                # A filesystem ETIMEDOUT is a TimeoutError too, but only the lock's own
                # deadline carries no errno.
                if isinstance(exc, TimeoutError) and exc.errno is None:
                    raise CollectionError(
                        "busy", "Another collection credential update is in progress."
                    ) from None
                raise CollectionError(
                    "runtime_unavailable",
                    "Cannot lock a file in the memtomem runtime directory; check its "
                    "permissions and that its filesystem supports file locks.",
                ) from None
            yield
            finished = True
    except LOCK_CALL_ERRORS_WIDE as exc:
        if not finished:
            raise
        # The change is already stored, so a failed release must not report it as failed.
        logger.warning("Could not release the collection credential lock: %s", exc)


def replace(collection: str, record: dict) -> None:
    with change_lock(collection):
        save(collection, record)


def _connection(record: dict) -> object:
    # Each Notion connect registers a new OAuth client, and refresh keeps its id, so the
    # client id names one connection across token rotation. Older records fall back.
    return record.get("client_id") or record["access_token"]


def block(collection: str, searched: dict) -> bool:
    """Refuse further searches on the connection *searched* used, until a reconnect.

    Returns False when that connection is no longer the stored one (replaced or removed
    while the search ran), which is left alone. Best effort: a block that cannot be
    saved leaves the connection open.
    """
    with change_lock(collection):
        record = load_held(collection)
        if record is None or _connection(record) != _connection(searched):
            return False
        if not record.get("blocked"):
            save(collection, {**record, "blocked": True})
        return True


def blocked_error() -> CollectionError:
    return CollectionError(
        "unsupported_scope",
        "This connection searched outside Notion and is blocked. "
        "Reconnect a personal Notion workspace with mm collection connect notion.",
    )


def disconnect(collection: str) -> None:
    with change_lock(collection):
        # A store whose delete is idempotent is always asked: on Windows a leftover copy
        # under another target is not visible to get_password but still has to go.
        if (
            getattr(_backend(), "idempotent_delete", False)
            or _operation("get_password", collection) is not None
        ):
            _operation("delete_password", collection)
