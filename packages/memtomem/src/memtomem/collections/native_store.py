"""A Windows credential store that keeps one target per secret.

keyring 25.7.0's ``WinVaultKeyring`` copies the previous credential to a second
``<user>@<service>`` target before it writes, and reads fall back to that copy when the
primary target is missing, so an interrupted disconnect can bring an old token back.
``WindowsVault`` keeps keyring's method names, so ``credentials._operation`` calls it the
same way.
"""

from __future__ import annotations

_NOT_FOUND = 1168


class ForeignCredentialError(PermissionError):
    """The primary target holds a credential stored under another ``UserName``."""


class WindowsVault:
    """Credential Manager generic credentials, read and written under the primary target only."""

    idempotent_delete = True

    def __init__(self, win32cred=None, pywintypes=None) -> None:
        if win32cred is None:
            import win32cred as native_cred

            win32cred = native_cred
        if pywintypes is None:
            import pywintypes as native_types

            pywintypes = native_types
        self._cred = win32cred
        self._error = pywintypes.error

    @staticmethod
    def _compound(service: str, user: str) -> str:
        # keyring's WinVaultKeyring keeps the previous credential under this target.
        return f"{user}@{service}"

    def _read(self, target: str) -> dict | None:
        try:
            return self._cred.CredRead(Type=self._cred.CRED_TYPE_GENERIC, TargetName=target)
        except self._error as exc:
            if exc.winerror == _NOT_FOUND:
                return None
            raise

    def _delete_owned(self, target: str, user: str) -> None:
        found = self._read(target)
        if found is None or found["UserName"] != user:
            return
        try:
            self._cred.CredDelete(Type=self._cred.CRED_TYPE_GENERIC, TargetName=target)
        except self._error as exc:
            if exc.winerror != _NOT_FOUND:
                raise

    def clear_legacy(self, service: str, user: str) -> None:
        """Remove the copy an earlier version left under keyring's second target.

        ``credentials.clear_legacy`` calls this before a rotating token is spent, so that a
        failure here costs nothing; ``set_password`` repeats it, which then normally finds nothing
        left to delete.
        """
        self._delete_owned(self._compound(service, user), user)

    def get_password(self, service: str, user: str) -> str | None:
        found = self._read(service)
        if found is None or found["UserName"] != user:
            return None
        blob = found["CredentialBlob"]
        if isinstance(blob, str):
            return blob
        try:
            return blob.decode("utf-16")
        except UnicodeDecodeError:
            return blob.decode("utf-8")

    def set_password(self, service: str, user: str, password: str) -> None:
        primary = self._read(service)
        if primary is not None and primary["UserName"] != user:
            raise ForeignCredentialError("The credential target belongs to another user name.")
        # Removed before the write, so a failure here stores nothing new.
        self.clear_legacy(service, user)
        self._cred.CredWrite(
            {
                "Type": self._cred.CRED_TYPE_GENERIC,
                "TargetName": service,
                "UserName": user,
                "CredentialBlob": password,
                "Comment": "Stored by memtomem",
                "Persist": self._cred.CRED_PERSIST_LOCAL_MACHINE,
            },
            0,
        )

    def delete_password(self, service: str, user: str) -> None:
        # The older copy goes first: an interrupted disconnect leaves the current credential.
        self._delete_owned(self._compound(service, user), user)
        self._delete_owned(service, user)
