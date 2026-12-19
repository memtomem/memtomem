"""OS-owned secret storage. Never select third-party or plaintext keyring backends."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from pathlib import Path

from memtomem._lock_errors import LOCK_CALL_ERRORS_WIDE
from memtomem._runtime_paths import ensure_runtime_dir, runtime_dir
from memtomem.collections.common import CollectionError, is_bearer_token
from memtomem.collections.native_store import ForeignCredentialError
from memtomem.context._atomic import _file_lock, async_file_lock

logger = logging.getLogger(__name__)

_SERVICE = "memtomem.live-collections"
_LOCK_TIMEOUT_S = 15.0
# How long a search waits for another search on the same collection to finish. The holder
# can take longer than the provider timeout (refresh, client teardown), so this is a
# deadline for contention, not a bound on the holder.
_SEARCH_LOCK_TIMEOUT_S = 30.0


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


def _lock_error(exc: OSError, busy: str) -> CollectionError:
    # A filesystem ETIMEDOUT is a TimeoutError too, but only the lock's own deadline
    # carries no errno.
    if isinstance(exc, TimeoutError) and exc.errno is None:
        return CollectionError("busy", busy)
    return CollectionError(
        "runtime_unavailable",
        "Cannot lock a file in the memtomem runtime directory; check its "
        "permissions and that its filesystem supports file locks.",
    )


def _prepare_runtime_dir() -> None:
    # Run inside the lock primitive, after async_file_lock's in-process guard and before
    # the lock file is opened, so a runtime directory removed while waiting for that guard
    # is recreated with 0o700, never default umask. A removal after the open is not seen.
    ensure_runtime_dir()


@contextmanager
def change_lock(collection: str):
    # Coordinate rotating refresh tokens, reconnect and disconnect across the CLI and MCP.
    # Only acquiring the lock is mapped here; errors from the caller's body pass through.
    finished = False
    try:
        with ExitStack() as held:
            try:
                path = runtime_dir() / f"collection-{collection}.lock"
                held.enter_context(
                    _file_lock(
                        path,
                        timeout=_LOCK_TIMEOUT_S,
                        create_parent=False,
                        prepare=_prepare_runtime_dir,
                    )
                )
            except OSError as exc:
                raise _lock_error(
                    exc, "Another collection credential update is in progress."
                ) from None
            yield
            finished = True
    except LOCK_CALL_ERRORS_WIDE as exc:
        if not finished:
            raise
        # The change is already stored, so a failed release must not report it as failed.
        logger.warning("Could not release the collection credential lock: %s", exc)


@asynccontextmanager
async def search_lock(collection: str) -> AsyncIterator[None]:
    """Run one search on *collection* at a time, across the CLI and MCP processes.

    A search that waits here reads the stored connection only after the one before it has
    recorded its outcome, so a result outside the provider's scope stops the next search
    before it is sent. Only acquiring the lock is mapped; errors from the body pass through.
    """
    finished = False
    try:
        async with AsyncExitStack() as held:
            try:
                path = runtime_dir() / f"collection-{collection}-search.lock"
                await held.enter_async_context(
                    async_file_lock(
                        path,
                        timeout=_SEARCH_LOCK_TIMEOUT_S,
                        create_parent=False,
                        prepare=_prepare_runtime_dir,
                    )
                )
            except OSError as exc:
                raise _lock_error(
                    exc, "Another search on this collection is in progress."
                ) from None
            yield
            finished = True
    except LOCK_CALL_ERRORS_WIDE as exc:
        if not finished:
            raise
        # The search is over, so a failed release must not report it as failed.
        logger.warning("Could not release the collection search lock: %s", exc)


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
    while the search ran), which is left alone. The search's unconfirmed record
    (:func:`begin_search`) refuses the next search even when this cannot be saved; this flag
    is what ``mm collection list`` reports.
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


def unconfirmed_error() -> CollectionError:
    return CollectionError(
        "unsupported_scope",
        "memtomem cannot confirm that another search on this Notion connection would stay "
        "inside Notion (an earlier search left it unconfirmed), so it was not sent. "
        "Reconnect a personal Notion workspace with mm collection connect notion.",
    )


def _unrecordable() -> CollectionError:
    return CollectionError(
        "runtime_unavailable",
        "Cannot record the search in the memtomem runtime directory, so it was not sent; "
        "check the directory's permissions and free space.",
    )


def _unconfirmed_path(collection: str, record: dict) -> Path:
    # One name per connection, so a reconnect starts clean and a leftover of another
    # connection is never read. The name carries a digest, never the token.
    digest = hashlib.sha256(str(_connection(record)).encode()).hexdigest()
    try:
        return ensure_runtime_dir() / f"collection-{collection}-{digest}.unconfirmed"
    except OSError:
        raise _unrecordable() from None


def check_unconfirmed(collection: str, record: dict) -> None:
    """Refuse when a search on *record*'s connection left its outcome unconfirmed.

    Anything at the path refuses, whatever it is or holds; only a missing entry lets the
    search go on, and a path that cannot be inspected refuses too.
    """
    path = _unconfirmed_path(collection, record)
    try:
        os.lstat(path)
    except FileNotFoundError:
        return
    except OSError:
        raise _unrecordable() from None
    raise unconfirmed_error()


def begin_search(collection: str, record: dict) -> None:
    """Record, before a query is sent on *record*'s connection, that its scope is unconfirmed.

    The record refuses every later search on that connection until :func:`end_search`
    removes it, which the caller does only once the provider confirmed the scope or no
    result was seen. A record that cannot be made refuses this search instead: the query is
    then not sent. Call it under :func:`search_lock`, and not from a worker thread, so that a
    cancelled caller cannot leave the change behind after the lock is released.
    """
    # Look first: an exclusive create over an existing directory fails with
    # FileExistsError on POSIX but with another error on Windows, which would report a
    # leftover record as an unusable runtime directory.
    check_unconfirmed(collection, record)
    path = _unconfirmed_path(collection, record)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise unconfirmed_error() from None
    except OSError:
        raise _unrecordable() from None
    try:
        os.close(fd)
    except OSError:
        # Nothing was sent, so the record must not outlive this refusal.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise _unrecordable() from None


def end_search(collection: str, record: dict) -> None:
    """Remove the record :func:`begin_search` made. A failure leaves later searches refused."""
    try:
        _unconfirmed_path(collection, record).unlink(missing_ok=True)
    except (OSError, CollectionError) as exc:
        logger.warning(
            "Could not clear the record of a finished %s search, so the next search on "
            "this connection will be refused: %s",
            collection,
            exc,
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
