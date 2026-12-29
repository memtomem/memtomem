"""Run Git to read, and only to read."""

from __future__ import annotations

import logging
import os
import subprocess  # nosec B404
from pathlib import Path

from memtomem.errors import Mem2MemError

logger = logging.getLogger(__name__)

_DROPPED_GIT_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_NAMESPACE",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)


class HistoryError(Mem2MemError):
    """Git could not answer."""


def git(root: Path, *args: str, stdin: bytes | None = None, timeout: float = 300) -> bytes:
    """Git's stdout. Reads only: no hooks, pagers, external diffs or network."""
    env = {k: v for k, v in os.environ.items() if k not in _DROPPED_GIT_VARIABLES}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    command = ["git", "--no-pager", "--no-replace-objects", "-C", str(root)]
    command += ["-c", "core.fsmonitor=false", "-c", "log.showSignature=false", *args]
    source: dict[str, object] = (
        {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    )
    try:
        # Fixed subcommands without a shell. Text from a question never becomes an argument.
        done = subprocess.run(  # type: ignore[call-overload]  # nosec B603
            command, check=False, capture_output=True, env=env, timeout=timeout, **source
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HistoryError(f"git {args[0]} could not be run ({type(exc).__name__})") from exc
    if done.returncode != 0:
        # Git's own message can hold paths of this computer, and the caller shows this one to
        # an agent, so it goes to the log.
        detail = done.stderr.decode("utf-8", "replace").strip()
        logger.debug("git %s failed (%d): %s", args[0], done.returncode, detail)
        if "dubious ownership" in detail:
            raise HistoryError(
                "Git does not trust this repository, because another user owns it "
                "(see safe.directory in `git help config`)"
            )
        raise HistoryError(f"git {args[0]} failed with exit code {done.returncode}")
    return bytes(done.stdout)
