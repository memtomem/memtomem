"""Runtime-state path resolution.

All cooperating memtomem processes rendezvous through one per-user path
that does not depend on the calling process's environment (#2037):

* POSIX: ``/tmp/memtomem-{euid}`` — literal ``/tmp``; ``XDG_RUNTIME_DIR``
  and the ``TMP*`` variables never affect writer identity.
* Windows: ``<FOLDERID_LocalAppData>\\Temp\\memtomem-0`` — resolved through
  the shell Known Folder API rather than ``TEMP``/``TMP``/``USERPROFILE``.

This stable anchor holds server/Web pid files, instance-registry sentinels,
the registry mutation sidecar, and the lifecycle barrier. It remains outside
the persistent ``~/.memtomem/`` store, preserving lazy MCP handshakes (#412).

For a transition period :func:`candidate_runtime_dirs` also returns the old
environment-derived locations. Those are read/fence candidates only; new
writers always use :func:`runtime_dir`.

Security posture for the runtime directory itself:

- Never follow a directory link — an attacker on a shared ``/tmp``
  could pre-create ``memtomem-{uid}`` as a link into the user's home,
  and a naive ``mkdir`` would silently no-op through it. Worse, the
  uninstall path stages and deletes what it finds under this directory,
  so a redirect here costs the user files outside it. ``os.stat`` with
  ``follow_symlinks=False`` catches symlinks, on every platform (Windows
  symlinks need Developer Mode/admin to create but are exploitable the
  same way once present). Junctions need their own check: they redirect
  identically while keeping ``S_IFDIR``, so ``S_ISLNK`` never sees one.
  Only this directory is judged — an ancestor may be a junction without
  being refused.
- POSIX only — refuse any pre-existing directory not owned by the
  effective uid or not at mode ``0o700``. This trades convenience for a
  predictable contract: a ``root``-owned leftover from ``sudo mm …`` or
  a mode-degraded dir raises :class:`PermissionError` with a remediation
  hint instead of silently writing the pid file into a world-readable
  directory. The only fix is ``rm -rf`` the runtime dir and retry.
- Windows — skip the mode-bit + owner-uid gates. NTFS synthesizes POSIX
  mode bits as ``0o666``/``0o777`` (the values do not reflect the real
  ACL), so ``& 0o077`` would always trip and ``ensure_runtime_dir`` would
  refuse the second invocation against its own previously-created dir.
  Proper NTFS owner-SID validation needs ``GetSecurityInfo`` and is out of
  scope; we rely on the OS-resolved LocalAppData known folder being per-user.

The literal POSIX name is a deliberate coordination protocol, with two
operational constraints. First, every peer must see the same host ``/tmp``
mount: ``PrivateTmp=`` and other per-service/polyinstantiated temporary
namespaces split the rendezvous and are unsupported. Second, a predictable
name in world-writable ``/tmp`` can be pre-created by another local user. The
owner/mode/redirect checks above make that a fail-closed denial of service,
never an unsafe follow; recovery may require an administrator because an
environment override would recreate the identity split this module removes.

Active pid, sentinel, and lifecycle files are BSD-flock-held. Standard
``systemd-tmpfiles`` ageing honors those locks, but an administrator-supplied
cleaner that ignores BSD locks can still unlink a live coordination name.
Such policies must exclude ``/tmp/memtomem-*``; the CLI cannot detect a name
that was unlinked while another process still holds its old inode.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import stat
import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Literal, TypeVar

from memtomem._store_identity import is_non_file_target, resolve_store_path


_TEST_RUNTIME_DIR_ENV = "_MEMTOMEM_TEST_RUNTIME_DIR"


def _test_runtime_dir_override() -> Path | None:
    """Return the pytest-only coordination root inherited by subprocesses.

    The full suite starts real server/Web subprocesses; without an inherited
    seam they would touch the developer's live per-user locks.  Requiring
    pytest's own marker as well as the private variable prevents this from
    becoming a supported production override that could recreate #2037.
    """
    raw = os.environ.get(_TEST_RUNTIME_DIR_ENV)
    if not raw or "PYTEST_CURRENT_TEST" not in os.environ:
        return None
    return Path(raw)


def _hint_quote(target: Path | str) -> str:
    """Quote *target* for embedding in a suggested removal command.

    The remediation hints below splice ``target`` into a copy-pasteable
    ``rm``/``rmdir`` invocation. ``target`` derives from the environment
    (``$XDG_RUNTIME_DIR``/``$TMPDIR``); a path with whitespace or shell
    metacharacters would otherwise yield a command that deletes the wrong
    path when pasted (``rm -rf /tmp/my dir/memtomem-501`` splits into two
    args). Prose renderings of the same path (the ``runtime dir {target}``
    prefix) go through :func:`scrub_text` instead — display-safe, not a shell
    token.

    A printable path is :func:`shlex.quote`-d. A path carrying any
    non-printable character (terminal control/escape sequences) renders in
    ANSI-C form (``$'...'``) with each non-printable expanded to ``\\xNN``
    escapes of its **filesystem bytes** (``os.fsencode``) — ``$'\\xNN'``
    produces raw bytes in both bash and zsh, so escaping code points would
    name a different path for anything multi-byte, and bash 3.2 (macOS) has
    no ``\\uNNNN`` at all. Display-safe *and* byte-for-byte resolving to
    the real path when pasted.

    :func:`shlex.quote` is POSIX-shell quoting. On PowerShell its
    single-quote form is also the literal (no ``$``/backtick expansion), so
    the hint stays paste-safe there too (the ANSI-C form is bash/zsh-only,
    but only ever appears for paths that are already hostile on any shell).
    ``cmd.exe`` is out of scope: it expands ``%VAR%`` regardless of any
    quoting and has no ``rm``, so these Unix-shaped hints are illustrative
    rather than literally executable there — a Windows-native rewrite is a
    separate change (see #1956).

    Quoting alone is not enough for a leading-hyphen path:
    ``shlex.quote("-rf/memtomem")`` returns it unchanged, and ``rm`` would
    then read it as options, not an operand. The call sites pair this with
    a ``--`` end-of-options marker so the quoted path is always treated as
    a filename (a relative ``$XDG_RUNTIME_DIR``/``$TMPDIR`` can begin with
    ``-``; an absolute one never does).
    """
    s = str(target)
    if all(ch.isprintable() for ch in s):
        return shlex.quote(s)
    out: list[str] = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "'":
            out.append("\\'")
        elif ch.isprintable():
            out.append(ch)
        else:
            out.extend(f"\\x{b:02x}" for b in os.fsencode(ch))
    return "$'" + "".join(out) + "'"


def _escape_unprintable(ch: str) -> list[str]:
    """Spell one non-printable character as display-safe escape tokens.

    Filesystem bytes (``os.fsencode``) first: a path decoded with
    ``surrogateescape`` round-trips to the exact bytes ``ls`` shows, and
    escaping code points instead would name different bytes for anything
    multi-byte.

    The fallback is for characters the filesystem encoding cannot spell in
    bytes at all, and which one those are is the encoding's business, not a
    fixed set: under POSIX UTF-8 with ``surrogateescape`` it is a surrogate
    outside ``U+DC80``-``U+DCFF`` (``os.fsencode("\\ud800")`` raises there,
    while Windows ``surrogatepass`` encodes it — PEP 529), and under an ASCII
    filesystem encoding it is anything above ``U+007F``. JSON puts such a
    value within reach — ``"model": "\\ud800"`` parses and validates — so it
    has to be spelled rather than crash its caller. ``\\uNNNN`` is what
    Python and JSON already use for it.

    Display-only: ``\\uNNNN`` is not ANSI-C quoting that bash 3.2
    understands, which is why :func:`_hint_quote` keeps its own byte-only
    loop for copy-pasteable commands.
    """
    try:
        return [f"\\x{b:02x}" for b in os.fsencode(ch)]
    except UnicodeEncodeError:
        return [f"\\u{ord(ch):04x}"]


def scrub_text(text: str) -> str:
    """Make environment-derived *text* safe to print as prose.

    Non-printable characters (terminal control/escape sequences smuggled
    into ``$XDG_RUNTIME_DIR`` or a workspace path) are replaced with
    ``\\xNN`` escapes of their **filesystem bytes** (``os.fsencode``), so
    nothing in the rendered message can move the cursor or retitle the
    terminal — even the prose ahead of the safely quoted command. Printable
    text — including non-ASCII — passes through untouched. Display-only:
    for a copy-paste *command*, use :func:`_hint_quote` instead.

    Total over ``str``, not only over strings that came off a filesystem:
    a character with no filesystem-byte spelling falls back to ``\\uNNNN``
    (see :func:`_escape_unprintable`).
    """
    if all(ch.isprintable() for ch in text):
        return text
    out: list[str] = []
    for ch in text:
        if ch.isprintable():
            out.append(ch)
        else:
            out.extend(_escape_unprintable(ch))
    return "".join(out)


RuntimeDirReason = Literal[
    "cannot_stat",
    "symlink",
    "junction",
    "not_directory",
    "wrong_owner",
    "unsafe_permissions",
    "missing_owner_access",
]

_T = TypeVar("_T")


def _required_validation_field(
    value: _T | None,
    *,
    reason: RuntimeDirReason,
    field: str,
) -> _T:
    """Return a reason-specific field or reject an invalid error instance."""
    if value is None:
        raise ValueError(f"runtime-dir reason {reason!r} requires {field}")
    return value


class RuntimeDirValidationError(PermissionError):
    """Structured runtime-dir refusal with long and concise renderings."""

    def __init__(
        self,
        target: Path,
        reason: RuntimeDirReason,
        *,
        cause: OSError | None = None,
        actual_uid: int | None = None,
        expected_uid: int | None = None,
        mode: int | None = None,
        unsafe_bits: int | None = None,
    ) -> None:
        self.target = target
        self.reason = reason
        self.cause = cause
        self.actual_uid = actual_uid
        self.expected_uid = expected_uid
        self.mode = mode
        self.unsafe_bits = unsafe_bits
        super().__init__(self._long_message())

    def _long_message(self) -> str:
        target = scrub_text(str(self.target))
        command_target = _hint_quote(self.target)
        if self.reason == "cannot_stat":
            cause = _required_validation_field(
                self.cause,
                reason=self.reason,
                field="cause",
            )
            return (
                f"runtime dir {target}: cannot stat ({scrub_text(str(cause))}). "
                "Remove it and retry."
            )
        if self.reason == "symlink":
            return (
                f"runtime dir {target} is a symlink; refusing to follow. "
                f"Remove it: rm -f -- {command_target}"
            )
        if self.reason == "junction":
            return (
                f"runtime dir {target} is a junction; refusing to follow. "
                f"Remove it: rmdir -- {command_target}"
            )
        if self.reason == "not_directory":
            return (
                f"runtime dir {target} exists but is not a directory. "
                f"Remove it: rm -f -- {command_target}"
            )
        if self.reason == "wrong_owner":
            actual_uid = _required_validation_field(
                self.actual_uid,
                reason=self.reason,
                field="actual_uid",
            )
            expected_uid = _required_validation_field(
                self.expected_uid,
                reason=self.reason,
                field="expected_uid",
            )
            return (
                f"runtime dir {target} is owned by uid {actual_uid} "
                f"(expected {expected_uid}). "
                "Ask an administrator to remove it, then retry:\n"
                f"rm -rf -- {command_target}"
            )
        if self.reason == "missing_owner_access":
            mode = _required_validation_field(
                self.mode,
                reason=self.reason,
                field="mode",
            )
            return (
                f"runtime dir {target} has mode 0o{mode:o}; the runtime dir "
                "requires owner read/write/execute (expected 0o700). "
                f"Remove it and retry: rm -rf -- {command_target}"
            )
        mode = _required_validation_field(
            self.mode,
            reason=self.reason,
            field="mode",
        )
        unsafe_bits = _required_validation_field(
            self.unsafe_bits,
            reason=self.reason,
            field="unsafe_bits",
        )
        return (
            f"runtime dir {target} has unsafe permissions 0o{mode:o} "
            f"(expected 0o700, group/world bits: 0o{unsafe_bits:o}). "
            f"Remove it and retry: rm -rf -- {command_target}"
        )

    def short_reason(self) -> str:
        """Return stable non-remediation text for a skipped candidate."""
        if self.reason == "cannot_stat":
            cause = _required_validation_field(
                self.cause,
                reason=self.reason,
                field="cause",
            )
            return f"cannot stat ({type(cause).__name__})"
        if self.reason == "symlink":
            return "symlink"
        if self.reason == "junction":
            return "junction"
        if self.reason == "not_directory":
            return "not a directory"
        if self.reason == "wrong_owner":
            actual_uid = _required_validation_field(
                self.actual_uid,
                reason=self.reason,
                field="actual_uid",
            )
            return f"owned by uid {actual_uid}"
        mode = _required_validation_field(
            self.mode,
            reason=self.reason,
            field="mode",
        )
        if self.reason == "missing_owner_access":
            return f"missing owner access 0o{mode:o}"
        return f"unsafe permissions 0o{mode:o}"


def _is_safe_dir(path: Path) -> bool:
    """POSIX-only safety gate: ``path`` must be a regular directory,
    owner-match the effective uid, and have no group/world permission
    bits. Callers must guard with ``os.name != "nt"`` — NTFS synthesizes
    POSIX mode bits and the owner check has no Windows equivalent here.

    Used by the ``$XDG_RUNTIME_DIR`` gate (where we silently fall
    through to the tempdir form on failure). ``lstat``-style semantics
    — we reject a symlink outright, never its target.
    """
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if stat.S_IMODE(st.st_mode) & 0o077:
        return False
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        return False
    return True


@lru_cache(maxsize=1)
def _windows_local_app_data() -> Path:
    """Resolve ``FOLDERID_LocalAppData`` without consulting environment vars.

    ``Path.home`` and ``tempfile.gettempdir`` both inherit caller-local
    environment, which is exactly the split #2037 removes.  The shell Known
    Folder API resolves the current token's LocalAppData location instead.
    Keep imports local so non-Windows interpreters never need Win32 ctypes
    symbols merely to import this module.
    """
    if os.name != "nt":
        raise OSError("FOLDERID_LocalAppData is only available on Windows")

    import ctypes
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    folder_id = _GUID(
        0xF1B32785,
        0x6FBA,
        0x4FCF,
        (ctypes.c_ubyte * 8)(0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91),
    )
    raw_path = ctypes.c_void_p()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    sh_get_known_folder_path = shell32.SHGetKnownFolderPath
    sh_get_known_folder_path.argtypes = [
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    sh_get_known_folder_path.restype = ctypes.c_long
    result = sh_get_known_folder_path(ctypes.byref(folder_id), 0, None, ctypes.byref(raw_path))
    if result != 0 or not raw_path.value:
        code = result & 0xFFFFFFFF
        raise OSError(f"SHGetKnownFolderPath(FOLDERID_LocalAppData) failed: 0x{code:08x}")
    try:
        return Path(ctypes.wstring_at(raw_path.value))
    finally:
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree(raw_path)


def _legacy_environment_runtime_dir() -> Path:
    """Resolve the pre-#2037 writer location for compatibility probes only."""
    if os.name != "nt":
        xdg = os.environ.get("XDG_RUNTIME_DIR", "")
        if xdg and _is_safe_dir(Path(xdg)):
            return Path(xdg) / "memtomem"

    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    return Path(tempfile.gettempdir()) / f"memtomem-{uid}"


def runtime_dir() -> Path:
    """Return the canonical coordination directory without creating it."""
    test_override = _test_runtime_dir_override()
    if test_override is not None:
        return test_override
    if os.name == "nt":
        return _windows_local_app_data() / "Temp" / "memtomem-0"
    # The literal shared path is the cross-environment coordination protocol,
    # not an untrusted temporary-file choice; ``ensure_runtime_dir`` validates
    # the predictable leaf before any writer uses it.
    return Path("/tmp") / f"memtomem-{os.geteuid()}"  # nosec B108


def candidate_runtime_dirs() -> list[Path]:
    """Return canonical and historical runtime dirs for transition probes.

    The canonical directory is always first. Historical candidates retain
    the pre-#2037 caller-derived XDG/temp path plus the deterministic systemd
    path that #2036 already probed. Writers must use :func:`runtime_dir` only.
    """
    test_override = _test_runtime_dir_override()
    if test_override is not None:
        return [test_override]

    uid = os.geteuid() if hasattr(os, "geteuid") else 0
    dirs = [
        runtime_dir(),
        _legacy_environment_runtime_dir(),
        Path(tempfile.gettempdir()) / f"memtomem-{uid}",
    ]
    if os.name != "nt":
        systemd_base = Path(f"/run/user/{uid}")
        if _is_safe_dir(systemd_base):
            dirs.append(systemd_base / "memtomem")
    seen: list[Path] = []
    for d in dirs:
        if d not in seen:
            seen.append(d)
    return seen


def validate_runtime_dir(target: Path) -> bool:
    """Validate one runtime directory without creating it.

    Returns ``False`` only when *target* is absent. Every existing path must
    satisfy the same redirect, ownership, and permission policy as
    :func:`ensure_runtime_dir`; otherwise ``PermissionError`` is raised with
    the existing remediation text. Read-only liveness probes use this helper
    for candidate directories that may belong to another process context.
    """
    try:
        st = os.stat(target, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RuntimeDirValidationError(target, "cannot_stat", cause=exc) from exc

    if stat.S_ISLNK(st.st_mode):
        raise RuntimeDirValidationError(target, "symlink")
    # Windows junctions redirect exactly like a symlink but keep
    # ``S_IFDIR``, so ``S_ISLNK`` above never sees them. Without this
    # every consumer treats the *target* as the runtime dir — and the
    # uninstall path stages and deletes what it finds there.
    if target.is_junction():
        raise RuntimeDirValidationError(target, "junction")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeDirValidationError(target, "not_directory")
    if os.name != "nt":
        if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
            raise RuntimeDirValidationError(
                target,
                "wrong_owner",
                actual_uid=st.st_uid,
                expected_uid=os.geteuid(),
            )
        mode = stat.S_IMODE(st.st_mode)
        unsafe = mode & 0o077
        if unsafe:
            raise RuntimeDirValidationError(
                target,
                "unsafe_permissions",
                mode=mode,
                unsafe_bits=unsafe,
            )
        # Owner rwx is as load-bearing as the absence of group/world bits, and
        # is not implied by it: a restrictive umask turns ``mkdir(mode=0o700)``
        # into 0o600, which passes the group/world test while making the
        # directory unusable — every lock and marker underneath it then fails
        # with ``PermissionError``.  Refuse it here rather than let a caller
        # discover it one file at a time.
        if mode & 0o700 != 0o700:
            raise RuntimeDirValidationError(target, "missing_owner_access", mode=mode)
    return True


def ensure_runtime_dir() -> Path:
    """Return the runtime directory, creating it with ``mode=0o700`` if missing.

    A pre-existing directory is validated: symlink, junction, wrong
    owner, or any group/world bit set raises :class:`PermissionError`
    with a removal hint. We never ``chmod`` an existing directory
    (silent permission changes would hide the underlying misconfiguration
    — and bypass any audit a sysadmin might run against the parent).

    On creation we ``chmod`` explicitly to ``0o700`` as a belt-and-suspenders
    fix for exotic ``umask`` values (e.g. ``umask 0o177`` would clear the
    owner-execute bit supplied to ``mkdir``, leaving an unusable directory
    on silent success).
    """
    return ensure_runtime_dir_at(runtime_dir())


def ensure_runtime_dir_at(target: Path) -> Path:
    """Validate/create an explicit canonical or historical runtime leaf.

    Destructive commands use this only while fencing derivable pre-#2037
    locations. Keeping the target lexical across the retry avoids resolving a
    different environment-derived directory after a concurrent mkdir.
    """
    if validate_runtime_dir(target):
        return target

    # Missing — create with 0o700, then chmod explicitly to neutralize any
    # umask that would have masked the mode bits. Both calls are racy if
    # another process interposes, but the worst case is a
    # FileExistsError → re-validate via recursion.
    try:
        target.mkdir(mode=0o700, exist_ok=False)
    except FileExistsError:
        return ensure_runtime_dir_at(target)
    # Creation is security-sensitive: every lock, PID marker, and presence
    # sentinel below this directory is trusted as same-user coordination.
    # Never turn a failed chmod into success, and on POSIX bind the chmod to
    # the inode we opened without following redirects.  The final identity
    # comparison catches a directory-to-symlink/rename swap between mkdir and
    # publication of the path.
    # A failure from here on leaves behind a directory this call created but
    # never finished securing.  A restrictive umask makes that concrete:
    # ``mkdir(mode=0o700)`` yields 0o600, and a failing ``fchmod`` below leaves
    # that 0o600 directory for the *next* call to find.  It is deliberately
    # left in place rather than cleaned up: removal here can only be
    # path-based, and both the mkdir-to-stat and the stat-to-rmdir window let
    # another party's directory take that name and be deleted instead.  The
    # owner-rwx rule in ``validate_runtime_dir`` is what makes leaving it safe
    # — the leftover is refused with remediation text on the next call rather
    # than adopted as usable.
    if os.name != "nt":
        flags = os.O_RDONLY
        flags |= getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_CLOEXEC", 0)
        fd = os.open(target, flags)
        try:
            os.fchmod(fd, 0o700)
            fd_stat = os.fstat(fd)
            path_stat = os.stat(target, follow_symlinks=False)
            if (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
                cause = OSError("runtime directory identity changed during creation")
                raise RuntimeDirValidationError(target, "cannot_stat", cause=cause) from cause
        finally:
            os.close(fd)
    else:
        os.chmod(target, 0o700)

    # Re-run the complete policy after creation.  Besides checking the mode,
    # this rejects a late redirect on platforms where O_NOFOLLOW is absent.
    if not validate_runtime_dir(target):  # pragma: no cover - mkdir proved existence
        cause = FileNotFoundError("runtime directory disappeared after creation")
        raise RuntimeDirValidationError(target, "cannot_stat", cause=cause) from cause
    return target


def store_pid_digest(db_path: Path | str) -> str | None:
    """Derive the per-store pid-file digest from a SQLite path (#1990).

    This is a **pre-open coordination key**, not authoritative store
    identity: it hashes the normalized path *text* (expanduser + non-strict
    ``resolve()`` + ``normcase``, force-lowered on macOS like
    ``context/projects.py:_normalize_for_scope_id``) so it exists before
    the DB file does — which is exactly when a fresh server must name its
    pid file. That is why it deliberately differs from
    ``_instance_registry.store_digest_for`` (inode identity, undefined
    pre-creation). Known limits, all fail-safe: hard links to one DB get
    distinct digests (missed contention warning; destructive gates are
    still covered by the DB-lock probe and the instance registry), and
    case folding on a case-sensitive macOS volume can collapse distinct
    files (a spurious same-store warning, never a skipped refusal).

    Returns ``None`` for the targets excluded from pid naming (``:memory:``,
    ``file:`` URIs), when resolving raises, and when ``stat``-ing the
    resolved path raises anything but ``FileNotFoundError``: a symlink loop
    still present after resolution, an ancestor without search permission,
    and on POSIX a component too long or a regular file used as a directory.
    Windows reports those two, and a path under a looped directory link, as
    ``FileNotFoundError``, so they keep a digest there. The ``stat`` goes
    through :func:`memtomem._store_identity.resolve_store_path` because
    ``Path.resolve`` returns a loop unresolved on Python 3.13 and later. A
    store file that does not exist yet is not a failure. Path text that
    cannot be encoded as UTF-8 also has no digest. Callers
    must degrade to the store-agnostic behavior: the server falls back to
    the transitional bare ``server.pid``; liveness probes fall back to
    scanning every ``server-*.pid`` (fail-closed).
    """
    if is_non_file_target(db_path):
        return None
    try:
        s = os.path.normcase(str(resolve_store_path(db_path)))
    except (OSError, RuntimeError, ValueError):
        return None
    if sys.platform == "darwin":
        s = s.lower()
    try:
        encoded = s.encode("utf-8")
    except UnicodeEncodeError:
        # POSIX can represent undecodable filename bytes as surrogate code points.
        return None
    return hashlib.sha256(encoded).hexdigest()[:16]


def server_pid_path(db_path: Path | str | None = None) -> Path:
    """Return the path to ``memtomem-server``'s pid / flock file.

    With *db_path*, the name is scoped to that store —
    ``server-<digest16>.pid`` via :func:`store_pid_digest` — so servers
    on different stores no longer contend for one per-user lock (#1990).
    Without it (or when no digest can be derived), the transitional bare
    ``server.pid`` is returned: the name servers started by older
    versions still hold, which liveness probes keep checking fail-closed.

    Does not create the parent directory — callers that intend to open the
    path for write should go through :func:`ensure_runtime_dir` first.
    """
    name = scoped_server_pid_name(db_path) if db_path is not None else None
    return runtime_dir() / (name or "server.pid")


def scoped_server_pid_name(db_path: Path | str) -> str | None:
    """``server-<digest16>.pid`` for *db_path*, or ``None`` with no digest.

    One :func:`store_pid_digest` call and no :func:`runtime_dir` lookup, so a
    liveness probe can choose its branch and name its file from one answer
    and resolve the runtime directory inside its own fail-closed handling.
    """
    digest = store_pid_digest(db_path)
    return None if digest is None else f"server-{digest}.pid"


def web_pid_path() -> Path:
    """Return the path to ``mm web``'s pid / flock file.

    Does not create the parent directory — callers that intend to open the
    path for write should go through :func:`ensure_runtime_dir` first.
    """
    return runtime_dir() / "web.pid"


_LEGACY_PID_NAME = ".server.pid"


def legacy_server_pid_path() -> Path:
    """Return the pre-relocation pid file path (``~/.memtomem/.server.pid``).

    No longer created or locked by servers as of #2003 (the transition-era
    B1 interlock is retired); retained for CLI liveness probes — which gate
    only on an exclusive pre-0.1.25 holder — and for ``mm uninstall``'s
    legacy-file inventory.

    ``Path.home()`` is evaluated every call so tests that monkeypatch
    ``HOME`` get the isolated path — import-time binding would capture
    the developer's real home and leak across the fixture.
    """
    return Path.home() / ".memtomem" / _LEGACY_PID_NAME
