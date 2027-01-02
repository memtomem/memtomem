"""Project memory keeps its scope across re-indexing (#2923).

A re-index classifies a file by path against the tiers registered at that
moment. Once a project tier is unregistered, re-writing a file in it would
stamp its rows ``user``, readable from every project. The rule enforced here:
rows stored as ``project_shared`` / ``project_local`` are never rewritten under
another scope or another project root. Changing either on purpose is
``mm context memory-migrate``'s job, which moves the file and its rows together.

The judge is pure. The engine applies it at the indexing chokepoint, holding
the source instead of writing, and the by-id rewrite surfaces apply it before
they write, so the refusal reaches the caller with nothing changed.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from memtomem._runtime_paths import _hint_quote
from memtomem.indexing.privacy_gate import RemedySurface
from memtomem.storage import sqlite_helpers
from memtomem.storage.sqlite_helpers import fold_path_form

PROJECT_SCOPES = frozenset({"project_shared", "project_local"})
_SCOPE_STRENGTH = {"user": 0, "project_local": 1, "project_shared": 2}


@dataclass(frozen=True)
class ScopeChange:
    """A stored project scope that a rewrite would replace."""

    stored_scope: str
    stored_root: str | None
    new_scope: str
    new_root: Path | None


def _is_nested_shared_in_local(
    stored_scope: str,
    old_root: str | None,
    new_scope: str,
    new_root: str | None,
) -> bool:
    """Whether ``(new_scope, new_root)`` is a shared tier nested inside ``old_root``'s local tier."""
    if stored_scope != "project_local" or new_scope != "project_shared":
        return False
    if old_root is None or new_root is None:
        return False
    if new_root == old_root:
        return True
    try:
        rel = PurePosixPath(new_root.replace("\\", "/")).relative_to(
            PurePosixPath(old_root.replace("\\", "/"))
        )
    except ValueError:
        return False
    return len(rel.parts) >= 2 and rel.parts[0] == ".memtomem" and rel.parts[1] == "memories.local"


def scope_change(
    stored: Iterable[tuple[str, str | None]],
    scope: str,
    project_root: Path | None,
    *,
    allow_nested_shared_escalation: bool = False,
) -> ScopeChange | None:
    """The first stored ``(scope, project_root)`` that writing ``scope`` / ``project_root`` loses.

    Only project rows are judged: a ``user`` row becoming project memory
    narrows who can read it. Roots compare by spelling, folded the way stored
    keys are, and are never resolved: a stored root whose directory has since
    become a symlink into another project must not compare equal to it.

    When ``allow_nested_shared_escalation`` is ``True`` (used by re-indexing,
    not by-id rewrites), a ``project_local`` row whose directory belongs to a
    nested ``project_shared`` tier under the same project's local tier is
    allowed to reconcile to ``project_shared`` (#3980).
    """
    new_root = fold_path_form(str(project_root)) if project_root is not None else None
    for stored_scope, stored_root in stored:
        if stored_scope not in PROJECT_SCOPES:
            continue
        old_root = fold_path_form(str(stored_root)) if stored_root is not None else None
        if stored_scope != scope or old_root != new_root:
            if allow_nested_shared_escalation and _is_nested_shared_in_local(
                stored_scope, old_root, scope, new_root
            ):
                continue
            return ScopeChange(stored_scope, stored_root, scope, project_root)
    return None


def weaker_stored_scope(
    stored: Iterable[tuple[str, str | None]], owning_tier: str | None
) -> tuple[str, str] | None:
    """Return ``(stored_scope, owning_tier)`` if any stored row is weaker than ``owning_tier`` (#3980)."""
    if owning_tier is None:
        return None
    target_strength = _SCOPE_STRENGTH.get(owning_tier, 0)
    for stored_scope, _ in stored:
        if _SCOPE_STRENGTH.get(stored_scope, 0) < target_strength:
            return (stored_scope, owning_tier)
    return None


def weaker_tier_detail(
    stored_scope: str,
    owning_tier: str,
    path: str,
    *,
    op: str,
    surface: RemedySurface = "neutral",
    can_reindex_in_place: bool = True,
) -> str:
    """Refusal detail when stored rows have a weaker scope than their directory's owning tier."""
    name = Path(path).name
    lead = (
        f"{op} refused: {name} is stored as {stored_scope}, which is weaker than its "
        f"directory's {owning_tier} tier; nothing was written."
    )
    if not can_reindex_in_place:
        tab = "the Sources tab of the web UI (mm web)" if surface == "mcp" else "the Sources tab"
        return (
            f"{lead} Re-indexing at this spelling cannot change its tier; remove the stale rows "
            f"from {tab} and re-index at the registered spelling, or edit the file directly instead."
        )
    if surface == "mcp":
        return (
            f"{lead} Re-index the file (mm index --force {_hint_quote(Path(path))}) so its rows "
            f"carry {owning_tier}, then retry."
        )
    return f"{lead} Re-index the source so its rows carry {owning_tier}, then retry."


def key_spellings(key: str) -> list[str]:
    """``key`` and, on macOS, its NFD spelling.

    Keys are written NFC-folded on macOS, but rows written before that fold
    keep their NFD key, which a lookup by the folded key does not find.
    """
    spellings = [key]
    if sqlite_helpers.FOLDS_UNICODE_FORMS:
        nfd = unicodedata.normalize("NFD", key)
        if nfd != key:
            spellings.append(nfd)
    return spellings


def scope_change_detail(
    change: ScopeChange, path: str, *, op: str | None = None, surface: RemedySurface = "neutral"
) -> str:
    """Why the source at ``path`` was refused or held, and the way forward.

    Only ``mcp`` names commands and host paths. The web shows the message as
    is and keeps host paths out of its responses, and ``neutral`` text also
    reaches the web through bulk indexing results, so both use the bare file
    name and no command.
    """
    name = Path(path).name
    if change.new_scope != change.stored_scope:
        what = (
            f"{name} holds {change.stored_scope} memory, but its tier is no longer "
            f"registered, so re-indexing it would store it as {change.new_scope} memory"
        )
    else:
        what = (
            f"{name} holds {change.stored_scope} memory of one project, but re-indexing it "
            "would store it as another project's"
        )
    lead = f"{op} refused: {what}; nothing was written." if op else f"{what}."
    if surface != "mcp":
        if change.new_scope != change.stored_scope:
            return f"{lead} Register the project's {change.stored_scope} tier again, then retry."
        return f"{lead} Move the file back to the project it was indexed in, then retry."
    migrate = (
        f"mm context memory-migrate {_hint_quote(Path(path))} --from {change.stored_scope} "
        "--to user --apply"
    )
    if change.new_scope != change.stored_scope:
        root = change.stored_root or "<project root>"
        return (
            f"{lead} Register the tier again (cd {_hint_quote(root)} && mm mem init --scope "
            f"{change.stored_scope}), or move the file out of it on purpose with {migrate}."
        )
    return f"{lead} Move the file back to {change.stored_root}, then retry."


def relinked_detail(name: str, *, op: str) -> str:
    """The refusal for a rewrite through a key that now resolves to another file."""
    return (
        f"{op} refused: {name} now resolves to another file (it became a symlink after it "
        "was indexed), so rewriting it would change that file instead; nothing was written."
    )


def path_changed_detail(name: str, *, op: str) -> str:
    """The refusal for a rewrite whose pre-image read could not be bound to its key (#3806).

    Unlike :func:`relinked_detail`, it claims only what was checked: the read
    found a link, a directory at the leaf or a non-directory on the key's path,
    or a resolution that did not name the key, and cannot tell which.
    """
    return (
        f"{op} refused: could not verify that the path still names the indexed source "
        f"{name} (a link or another file may stand on it now); nothing was written."
    )


def twin_detail(key: str, twin: str, *, op: str, surface: RemedySurface = "neutral") -> str:
    """The refusal for a rewrite through a key whose file is also stored as ``twin`` (#3408).

    Removing lines through one spelling would leave the other spelling's rows
    serving them, which is how deleting "the duplicate" removed the only copy.
    The way out is the Sources tab's delete, which removes one stored key's
    rows and does not touch the file. That tab does not list every source (it
    hides held and pending ones and a project's ``memories.local`` tier), so
    the text names the tab conditionally and says what to do when it lists
    neither spelling, rather than predicting what the tab shows. As in
    :func:`scope_change_detail`, only ``mcp`` names host paths and commands.
    """
    name = Path(key).name
    if surface == "mcp":
        what = (
            f"{op} refused: the store holds {name} under two spellings of its path, "
            f"{key} and {twin}"
        )
        tab = "the Sources tab of the web UI (mm web)"
    else:
        what = f"{op} refused: {name} is indexed under two spellings of its path"
        tab = "the Sources tab"
    return (
        f"{what}; removing lines through one would leave the other's rows serving them, "
        f"and nothing was written. If {tab} lists either spelling, delete the stale one's "
        "rows there, which removes index rows only and does not change the file, then retry; "
        "if it lists neither, edit the file directly instead."
    )


def mixed_rebuild_detail(
    key: str, namespaces: Iterable[str], *, op: str, surface: RemedySurface = "neutral"
) -> str:
    """The refusal for a rewrite whose re-index would rebuild a mixed file (#3409).

    Rows under a legacy Unicode spelling make the re-index rewrite the whole
    file, which puts chunks of several namespaces in one. As in
    :func:`scope_change_detail`, only ``mcp`` names host paths and commands.
    """
    what = (
        f"{op} refused: {Path(key).name} is indexed under an older Unicode spelling of its path "
        f"and its chunks span several namespaces ({', '.join(sorted(namespaces))}); re-indexing "
        "it would put them all in one, and nothing was written."
    )
    if surface == "mcp":
        return (
            f"{what} To do that on purpose, run `mm index --force --namespace <name> "
            f"{_hint_quote(key)}`, then look the chunk up again and retry. To keep the "
            "namespaces apart, use a separate file for each."
        )
    return f"{what} Split the file so each namespace has its own, then retry."


def scope_held_notice(op: str) -> str:
    """What a by-id rewrite tells its caller when its re-index held the source instead.

    The early check passed, so the tier was unregistered while the rewrite ran.
    """
    return (
        f"The {op} is on disk, but the file's project tier stopped being registered while it "
        "ran, so the file's memory is held (hidden from search) instead of re-indexed as "
        "another scope. Register the tier again to lift the hold."
    )
