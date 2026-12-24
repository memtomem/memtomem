"""What a stdio bridge and a shared daemon compare before a session joins (#3381).

Sharing a daemon is the user's assertion that two clients want the same
server: the name says so. The comparison only refuses the differences that are
cheap to see, and each side computes every field once, with the functions
below, so the two answers can only differ where the processes do:

``env``
    Every variable whose name starts with ``MEMTOMEM_`` or ``LANGFUSE_``, in
    any case, as ``[name, sha256(value)]`` in environment order, after
    ``.env`` was applied. The name carries the provenance (an exported value
    and one from ``config.json`` differ by name), and no value leaves the
    process. Equal variables in another order also differ, which can only
    turn a session away that could have joined.
``tools``
    The tool mode and the extra tool names, read from the environment the
    server reads them from: the one it was started with, before ``.env``.
``home``
    ``HOME``, which locates ``config.json``. A joined session gets the
    daemon's live configuration, so equal ``HOME`` names the same file, not
    the same settings.
``store``
    The resolved store path. The file behind the path is not compared: a
    daemon keeps serving the file it opened when another is put in its place,
    as a standalone server does, and a session with the same path joins it.
``install``
    Which code runs. For a package installed from an index, what was installed
    rather than where: uvx builds an environment at a new path whenever any
    dependency resolves to another version (#4393). It is compared by the
    version, a digest of the package's ``RECORD`` rows, the interpreter it runs
    on, and a digest of the names of all installed distributions, which tells
    apart environments with and without an optional package. For any other
    install (editable, from a path, shadowed by ``PYTHONPATH``), and whenever
    one of the conditions cannot be confirmed: ``sys.prefix``, the directory
    the package was loaded from and its version. See :func:`install_fields`.

Every value is a string, ``None`` or a list of them, so the JSON is stable.

Dependency versions are not a field: the daemon serves every request with its
own packages, so a session whose versions differ is admitted, and ``mem_status``
tells it (:func:`dependency_digest`).
Importable without the server.
"""

from __future__ import annotations

import csv
import functools
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FIELDS = ("env", "tools", "home", "store", "install")
_ENV_PREFIXES = ("memtomem_", "langfuse_")


def env_fingerprint(environ: Mapping[str, str]) -> list[list[str]]:
    return [
        [name, hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()]
        for name, value in environ.items()
        if name.lower().startswith(_ENV_PREFIXES)
    ]


def tool_surface_request(environ: Mapping[str, str]) -> list[Any]:
    """``[mode, sorted extra tool names]``, read as :mod:`memtomem.server` reads them."""
    mode = environ.get("MEMTOMEM_TOOL_MODE", "core").lower()
    extras = {t.strip() for t in environ.get("MEMTOMEM_EXTRA_TOOLS", "").split(",") if t.strip()}
    return [mode, sorted(extras)]


@dataclass(frozen=True)
class Inventory:
    """The installed distributions, as the two digests that leave the process."""

    memtomem: tuple[importlib.metadata.Distribution, ...]
    names: str
    versions: str


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode("utf-8")).hexdigest()


def take_inventory(found: Iterable[importlib.metadata.Distribution]) -> Inventory | None:
    """What *found* holds, or ``None`` when any of it has no name or version.

    An incomplete inventory equals nothing: two environments that both fail to
    name a package have not been shown to hold the same one.
    """
    own: list[importlib.metadata.Distribution] = []
    pairs: list[tuple[str, str]] = []
    try:
        for dist in found:
            metadata = dist.metadata
            name, version = metadata.get("Name"), metadata.get("Version")
            if not name or not version:
                return None
            name = re.sub(r"[-_.]+", "-", name).lower()
            pairs.append((name, version))
            if name == "memtomem":
                own.append(dist)
        pairs.sort()
        return Inventory(tuple(own), _digest([name for name, _ in pairs]), _digest(pairs))
    except Exception:
        return None


@functools.lru_cache(maxsize=1)
def _inventory() -> Inventory | None:
    """This process's inventory, read once: listing it opens every ``METADATA``."""
    try:
        found = importlib.metadata.distributions()
    except Exception:
        return None
    return take_inventory(found)


def dependency_digest() -> str | None:
    """A digest of every installed package's name and version, or ``None`` when unknown."""
    inventory = _inventory()
    return inventory.versions if inventory is not None else None


def _record_digest(dist: importlib.metadata.Distribution) -> str | None:
    """A digest of the package files an index install recorded, or ``None``.

    Only the ``memtomem/`` rows: the rows of the console scripts hash the
    environment's own path, and pip adds the bytecode it compiled.
    """
    if dist.read_text("direct_url.json") is not None:
        return None  # installed from a path, a URL or a repository
    rows: list[tuple[str, str]] = []
    # Strict: an unterminated quote would otherwise swallow the rows after it.
    for row in csv.reader((dist.read_text("RECORD") or "").splitlines(), strict=True):
        if not row:
            continue
        if row[0].endswith(".dist-info/direct_url.json"):
            return None
        if not row[0].startswith("memtomem/") or row[0].endswith(".pyc"):
            continue
        if len(row) < 2 or not row[1]:
            return None
        rows.append((row[0], row[1]))
    if "memtomem/__init__.py" not in {path for path, _ in rows}:
        return None
    return _digest(sorted(rows))


def index_install(
    inventory: Inventory | None, *, package_dir: Path, version: str
) -> list[str] | None:
    """The ``install`` field of a package installed from an index, or ``None``.

    ``None`` unless every condition is confirmed, and the paths are compared
    then, so a doubt can only turn a session away.
    """
    # ``PYTHONPATH`` can put other code in front of any installed package
    # without changing what is installed.
    if inventory is None or os.environ.get("PYTHONPATH"):
        return None
    if len(inventory.memtomem) != 1:
        return None
    (dist,) = inventory.memtomem
    try:
        recorded = Path(str(dist.locate_file("memtomem")))
        if not recorded.is_dir() or recorded.resolve() != package_dir.resolve():
            return None
        record = _record_digest(dist)
        # The interpreter by its location: two builds of one Python version can
        # differ in what they support (SQLite extension loading, for one). By
        # its version too, since ``/usr`` holds several and is upgraded in
        # place, and by the machine, since a universal build runs as either
        # architecture.
        interpreter = [
            os.path.realpath(sys.base_prefix),
            f"{sys.implementation.name}-{platform.python_version()}",
            platform.machine(),
        ]
    except Exception:
        return None
    if record is None or not all(interpreter):
        return None
    return ["index", version, record, *interpreter, inventory.names]


def package_on_disk() -> tuple[int, ...] | None:
    """Which file the loaded package's ``__init__.py`` is now, or ``None`` if gone.

    A daemon compares it with the one it started from. ``uv cache prune`` removes
    the environment of a running daemon and an upgrade in place replaces it;
    either way its next first import no longer gets the code it was admitted as.
    Not the change time: another hard link to the same file changes that.
    """
    import memtomem

    try:
        found = os.stat(memtomem.__file__)
    except OSError:
        return None
    return (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns)


def install_fields() -> list[str]:
    """What identifies the running code, tagged with how it was identified."""
    import memtomem

    # The parent first: following a linked ``__init__.py`` would name the
    # directory of the link's target, not the one the other modules load from.
    package_dir = Path(memtomem.__file__).parent
    found = index_install(_inventory(), package_dir=package_dir, version=memtomem.__version__)
    if found is not None:
        return found
    return ["path", sys.prefix, str(package_dir.resolve()), memtomem.__version__]


def local_fields(*, tools: list[Any], store: Path) -> dict[str, Any]:
    """This process's fields, with ``.env`` already applied to ``os.environ``."""
    return {
        "env": env_fingerprint(os.environ),
        "tools": tools,
        "home": os.environ.get("HOME"),
        "store": str(store),
        "install": install_fields(),
    }


def differences(ours: Mapping[str, Any], theirs: Mapping[str, Any]) -> list[str]:
    """What differs, by field name and, for ``env``, by variable name. No values."""
    found: list[str] = []
    for name in FIELDS:
        mine, other = ours.get(name), theirs.get(name)
        if name == "env" and isinstance(mine, list) and isinstance(other, list):
            if mine != other:
                found.append(_env_difference(mine, other))
        elif mine != other:
            found.append(name)
    return found


def _env_difference(mine: list[Any], other: list[Any]) -> str:
    try:
        a = {str(k): str(v) for k, v in mine}
        b = {str(k): str(v) for k, v in other}
    except (TypeError, ValueError):
        return "env"
    names = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
    if not names:
        return "env (order)"
    return "env (" + ", ".join(names) + ")"


def malformed(fields: object) -> str | None:
    """Why ``fields`` is not a complete field set, or ``None``."""
    if not isinstance(fields, dict):
        return "admission fields are missing"
    missing = [name for name in FIELDS if name not in fields]
    if missing:
        return "admission fields are missing: " + ", ".join(missing)
    return None
