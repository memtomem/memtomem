"""Windows collection credentials stay under one Credential Manager target (#3856)."""

import json
import sys
import uuid
from types import ModuleType, SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.collections import credentials, notion_auth
from memtomem.collections.common import CollectionError
from memtomem.collections.native_store import WindowsVault

PRIMARY = "memtomem.live-collections.notion"
COMPOUND = "notion@memtomem.live-collections.notion"


class FakeWinError(Exception):
    def __init__(self, winerror, funcname):
        super().__init__(winerror, funcname, "fake")
        self.winerror = winerror
        self.funcname = funcname


class FakeCredentialManager:
    """``win32cred`` over a dict, with the not-found error keyring checks for."""

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_ENTERPRISE = 3
    CRED_PERSIST_LOCAL_MACHINE = 2

    def __init__(self):
        self.targets = {}
        self.calls = []
        self.fail = set()

    def _call(self, name, target):
        self.calls.append((name, target))
        if (name, target) in self.fail:
            raise FakeWinError(5, name)

    def put(self, target, user, value):
        self.targets[target] = {
            "TargetName": target,
            "UserName": user,
            "CredentialBlob": value.encode("utf-16-le"),
        }

    def value(self, target):
        return self.targets[target]["CredentialBlob"].decode("utf-16-le")

    def CredRead(self, Type, TargetName):  # noqa: N802, N803
        self._call("CredRead", TargetName)
        if TargetName not in self.targets:
            raise FakeWinError(1168, "CredRead")
        return dict(self.targets[TargetName])

    def CredWrite(self, Credential, Flags):  # noqa: N802, N803
        self._call("CredWrite", Credential["TargetName"])
        blob = Credential["CredentialBlob"]
        self.targets[Credential["TargetName"]] = {
            **Credential,
            "CredentialBlob": blob.encode("utf-16-le") if isinstance(blob, str) else blob,
        }

    def CredDelete(self, Type, TargetName):  # noqa: N802, N803
        self._call("CredDelete", TargetName)
        if TargetName not in self.targets:
            raise FakeWinError(1168, "CredDelete")
        del self.targets[TargetName]


@pytest.fixture
def manager(monkeypatch, tmp_path):
    """Select the Windows store in ``credentials._backend`` over a fake Credential Manager."""
    fake = FakeCredentialManager()
    win32cred = ModuleType("win32cred")
    for name in ("CRED_TYPE_GENERIC", "CRED_PERSIST_ENTERPRISE", "CRED_PERSIST_LOCAL_MACHINE"):
        setattr(win32cred, name, getattr(fake, name))
    for name in ("CredRead", "CredWrite", "CredDelete"):
        setattr(win32cred, name, getattr(fake, name))
    pywintypes = ModuleType("pywintypes")
    pywintypes.error = FakeWinError
    monkeypatch.setitem(sys.modules, "win32cred", win32cred)
    monkeypatch.setitem(sys.modules, "pywintypes", pywintypes)
    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(credentials, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(credentials, "ensure_runtime_dir", lambda: tmp_path)
    return fake


def test_replace_keeps_no_copy_of_the_previous_token(manager):
    credentials.replace("notion", {"access_token": "first"})
    credentials.replace("notion", {"access_token": "second"})
    assert set(manager.targets) == {PRIMARY}
    assert manager.targets[PRIMARY]["Persist"] == FakeCredentialManager.CRED_PERSIST_LOCAL_MACHINE
    assert credentials.load("notion") == {"access_token": "second"}


def test_interrupted_disconnect_never_restores_an_older_token(manager):
    credentials.replace("notion", {"access_token": "first"})
    credentials.replace("notion", {"access_token": "second"})
    manager.put(COMPOUND, "notion", '{"access_token": "first"}')
    manager.fail.add(("CredDelete", COMPOUND))
    with pytest.raises(CollectionError):
        credentials.disconnect("notion")
    assert credentials.load("notion") == {"access_token": "second"}


def test_a_leftover_copy_is_not_read_as_the_connection(manager):
    manager.put(COMPOUND, "notion", '{"access_token": "stale"}')
    assert credentials.load("notion") is None


@pytest.mark.parametrize(
    "stored",
    [(), (PRIMARY,), (COMPOUND,), (PRIMARY, COMPOUND)],
    ids=["empty", "primary", "compound", "both"],
)
def test_disconnect_removes_every_target_and_repeats_cleanly(manager, stored):
    for target in stored:
        manager.put(target, "notion", '{"access_token": "token"}')
    for _ in range(2):
        result = CliRunner().invoke(cli, ["collection", "disconnect", "notion"])
        assert result.exit_code == 0, result.output
        assert "Disconnected notion." in result.output
        assert manager.targets == {}


def test_a_failed_disconnect_is_reported_by_the_cli(manager):
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredDelete", COMPOUND))
    result = CliRunner().invoke(cli, ["collection", "disconnect", "notion"])
    assert result.exit_code != 0
    assert "Disconnected" not in result.output
    assert "credential store" in result.output


def test_failed_cleanup_stores_nothing_and_is_not_retried(manager):
    manager.put(PRIMARY, "notion", '{"access_token": "current"}')
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredDelete", COMPOUND))
    with pytest.raises(CollectionError) as refused:
        credentials.replace("notion", {"access_token": "new"})
    assert refused.value.code == "keyring_unavailable"
    assert manager.value(PRIMARY) == '{"access_token": "current"}'
    assert [call for call in manager.calls if call[0] != "CredRead"] == [("CredDelete", COMPOUND)]


@pytest.mark.parametrize("with_primary", [True, False], ids=["connected", "compound-only"])
def test_failed_write_after_cleanup_leaves_no_copy(manager, with_primary):
    if with_primary:
        manager.put(PRIMARY, "notion", '{"access_token": "current"}')
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredWrite", PRIMARY))
    with pytest.raises(CollectionError):
        credentials.replace("notion", {"access_token": "new"})
    assert COMPOUND not in manager.targets
    expected = {"access_token": "current"} if with_primary else None
    assert credentials.load("notion") == expected
    assert [call for call in manager.calls if call[0] == "CredWrite"] == [("CredWrite", PRIMARY)]


def test_a_target_owned_by_another_user_name_is_left_alone(manager):
    manager.put(PRIMARY, "someone-else", "theirs")
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    before = {target: dict(entry) for target, entry in manager.targets.items()}
    with pytest.raises(CollectionError) as refused:
        credentials.replace("notion", {"access_token": "new"})
    assert manager.targets == before
    assert credentials.load("notion") is None
    # Retrying or unlocking cannot fix this, so it is not reported as a store outage, and the
    # message names neither the other user name nor the stored entry (#3865).
    assert refused.value.code == "credential_conflict"
    message = str(refused.value)
    assert "different user name" in message
    for leaked in ("someone-else", "theirs", PRIMARY, "unavailable or locked"):
        assert leaked not in message


EXPIRED = {"access_token": "old", "expires_at": 1, "refresh_token": "one", "client_id": "native"}


def _token_endpoint(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)
    )


def _rotated_reply():
    return httpx.Response(
        200,
        json={
            "access_token": "new",
            "token_type": "bearer",
            "refresh_token": "two",
            "expires_in": 3600,
        },
    )


def test_failed_legacy_cleanup_sends_no_refresh_request(manager, monkeypatch):
    # A rotated refresh token cannot be stored when the cleanup before the write fails, and the
    # one still stored is spent by the request (#3865).
    manager.put(PRIMARY, "notion", json.dumps(EXPIRED))
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredDelete", COMPOUND))
    before = {target: dict(entry) for target, entry in manager.targets.items()}
    requests = []
    _token_endpoint(monkeypatch, lambda req: requests.append(req) or _rotated_reply())
    with pytest.raises(CollectionError) as refused:
        notion_auth.usable_record(EXPIRED)
    assert refused.value.code == "keyring_unavailable"
    assert requests == []
    assert manager.targets == before


def test_legacy_copy_is_gone_before_the_refresh_request_is_sent(manager, monkeypatch):
    manager.put(PRIMARY, "notion", json.dumps(EXPIRED))
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    seen = []

    def token(req):
        seen.append(COMPOUND in manager.targets)
        return _rotated_reply()

    _token_endpoint(monkeypatch, token)
    assert notion_auth.usable_record(EXPIRED)["refresh_token"] == "two"
    assert seen == [False]
    assert set(manager.targets) == {PRIMARY}
    assert credentials.load("notion")["refresh_token"] == "two"


@pytest.mark.parametrize("stored", ["fresh", "blocked"])
def test_legacy_cleanup_waits_for_the_locked_guards(manager, monkeypatch, stored):
    # A connection that needs no refresh, or that another process blocked, never reaches the
    # cleanup, so a store that cannot remove the copy does not fail it.
    record = {**EXPIRED, "expires_at": None} if stored == "fresh" else {**EXPIRED, "blocked": True}
    manager.put(PRIMARY, "notion", json.dumps(record))
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredDelete", COMPOUND))
    manager.calls.clear()
    _token_endpoint(monkeypatch, lambda req: pytest.fail("sent a request"))
    if stored == "fresh":
        assert notion_auth.usable_record(EXPIRED) == record
    else:
        with pytest.raises(CollectionError) as refused:
            notion_auth.usable_record(EXPIRED)
        assert refused.value.code == "unsupported_scope"
    assert ("CredRead", COMPOUND) not in manager.calls
    assert ("CredDelete", COMPOUND) not in manager.calls


def test_refresh_leaves_a_legacy_named_entry_of_another_user_name_alone(manager, monkeypatch):
    manager.put(PRIMARY, "notion", json.dumps(EXPIRED))
    manager.put(COMPOUND, "someone-else", "theirs")
    manager.calls.clear()
    seen = []

    def token(req):
        seen.append(("CredRead", COMPOUND) in manager.calls)
        return _rotated_reply()

    _token_endpoint(monkeypatch, token)
    assert notion_auth.usable_record(EXPIRED)["refresh_token"] == "two"
    assert seen == [True]
    assert manager.targets[COMPOUND]["UserName"] == "someone-else"
    assert manager.value(COMPOUND) == "theirs"


@pytest.mark.parametrize("foreign", [PRIMARY, COMPOUND], ids=["primary", "compound"])
def test_disconnect_removes_only_this_users_targets(manager, foreign):
    owned = COMPOUND if foreign == PRIMARY else PRIMARY
    manager.put(foreign, "someone-else", "theirs")
    manager.put(owned, "notion", '{"access_token": "token"}')
    credentials.disconnect("notion")
    assert set(manager.targets) == {foreign}
    assert manager.value(foreign) == "theirs"


def test_a_target_removed_between_read_and_delete_is_not_an_error(manager):
    manager.put(PRIMARY, "notion", '{"access_token": "token"}')
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    delete = manager.CredDelete

    def vanished_first(Type, TargetName):  # noqa: N803
        if TargetName == COMPOUND:
            del manager.targets[COMPOUND]
        return delete(Type=Type, TargetName=TargetName)

    sys.modules["win32cred"].CredDelete = vanished_first
    credentials.disconnect("notion")
    assert manager.targets == {}


@pytest.mark.parametrize("target", [PRIMARY, COMPOUND], ids=["primary", "compound"])
def test_a_read_error_is_reported_not_taken_as_absent(manager, target):
    manager.put(PRIMARY, "notion", '{"access_token": "current"}')
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredRead", target))
    with pytest.raises(CollectionError) as refused:
        credentials.disconnect("notion")
    assert refused.value.code == "keyring_unavailable"
    with pytest.raises(CollectionError):
        credentials.replace("notion", {"access_token": "new"})
    manager.fail.clear()
    assert manager.value(PRIMARY) == '{"access_token": "current"}'


def test_failed_primary_delete_keeps_the_current_token(manager):
    manager.put(PRIMARY, "notion", '{"access_token": "current"}')
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    manager.fail.add(("CredDelete", PRIMARY))
    with pytest.raises(CollectionError):
        credentials.disconnect("notion")
    assert set(manager.targets) == {PRIMARY}
    assert credentials.load("notion") == {"access_token": "current"}


def test_block_does_not_revive_a_leftover_copy(manager):
    manager.put(COMPOUND, "notion", '{"access_token": "older"}')
    assert credentials.block("notion", {"access_token": "older"}) is False
    assert set(manager.targets) == {COMPOUND}
    assert credentials.load("notion") is None


@pytest.mark.parametrize("failure", [ImportError, OSError, AttributeError])
def test_a_store_that_cannot_start_is_reported_as_unavailable(monkeypatch, failure):
    started = []

    def broken(*args, **kwargs):
        started.append(failure)
        raise failure("cannot start")

    monkeypatch.setattr(credentials, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr("memtomem.collections.native_store.WindowsVault", broken)
    with pytest.raises(CollectionError) as refused:
        credentials.load("notion")
    assert started == [failure]
    assert refused.value.code == "keyring_unavailable"
    assert "Windows Credential Manager" in str(refused.value)


def test_a_keyring_written_utf16_value_reads_back(manager):
    manager.put(PRIMARY, "notion", '{"access_token": "written-by-keyring"}')
    assert credentials.load("notion") == {"access_token": "written-by-keyring"}


def test_failed_write_that_kept_the_value_is_not_written_again(monkeypatch, tmp_path):
    store = {"notion": '{"access_token": "working"}'}
    writes = []

    class KeepsValueOnFailure:
        def get_password(self, service, name):
            return store.get(name)

        def set_password(self, service, name, data):
            writes.append(data)
            raise RuntimeError("write refused")

    monkeypatch.setattr(credentials, "_backend", KeepsValueOnFailure)
    monkeypatch.setattr(credentials, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(credentials, "ensure_runtime_dir", lambda: tmp_path)
    with pytest.raises(CollectionError):
        credentials.replace("notion", {"access_token": "replacement"})
    assert writes == ['{"access_token": "replacement"}']
    assert credentials.load("notion") == {"access_token": "working"}


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows Credential Manager")
def test_real_credential_manager_round_trip():
    keyring_windows = pytest.importorskip("keyring.backends.Windows")
    import pywintypes
    import win32cred

    def absent_ok(call, target):
        try:
            return call(Type=win32cred.CRED_TYPE_GENERIC, TargetName=target)
        except pywintypes.error as exc:
            if exc.winerror != 1168:
                raise
            return None

    service = f"memtomem.test-3856.{uuid.uuid4().hex}"
    user = "notion"
    compound = f"{user}@{service}"
    legacy = keyring_windows.WinVaultKeyring()
    legacy.persist = "local machine"
    vault = WindowsVault()

    def stored(target):
        return absent_ok(win32cred.CredRead, target)

    try:
        legacy.set_password(service, user, "first")
        legacy.set_password(service, user, "second")
        assert stored(compound) is not None
        assert vault.get_password(service, user) == "second"
        vault.set_password(service, user, "third")
        assert stored(compound) is None
        assert stored(service)["Persist"] == win32cred.CRED_PERSIST_LOCAL_MACHINE
        assert vault.get_password(service, user) == "third"
        win32cred.CredDelete(Type=win32cred.CRED_TYPE_GENERIC, TargetName=service)
        legacy.set_password(service, user, "fourth")
        legacy.set_password(service, user, "fifth")
        win32cred.CredDelete(Type=win32cred.CRED_TYPE_GENERIC, TargetName=service)
        assert legacy.get_password(service, user) == "fourth"
        assert vault.get_password(service, user) is None
        vault.delete_password(service, user)
        assert stored(service) is None and stored(compound) is None
        vault.delete_password(service, user)
    finally:
        for target in (service, compound):
            absent_ok(win32cred.CredDelete, target)
