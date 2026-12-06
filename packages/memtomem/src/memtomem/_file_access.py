"""Filesystem probes for operations that must distinguish absence from denied access."""

import errno
import os
from pathlib import Path


def stat_if_present(path: Path) -> os.stat_result | None:
    """Keep missing paths distinct from EACCES, which Path.exists() suppresses on 3.14+."""
    try:
        return path.stat()
    except OSError as exc:
        # Keep pathlib's absent/invalid-path cases, including a Windows drive
        # that is not ready, an invalid name, or an unresolvable link.
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP) or getattr(
            exc, "winerror", None
        ) in (21, 123, 1921):
            return None
        raise


def inaccessible_path_message(path: Path | str | None) -> str:
    return f"Path is not accessible: {path}" if path is not None else "Path is not accessible"
