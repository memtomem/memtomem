"""File-backed Pinned Context blocks and deterministic context composition."""

from __future__ import annotations

import errno
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from memtomem import privacy
from memtomem.config import Mem2MemConfig, TargetScope
from memtomem.context._atomic import atomic_write_text
from memtomem.errors import ConfigError
from memtomem.source_provenance import READ_ONLY_TARGET_DETAIL
from memtomem.memory_scope import (
    EMPTY_MEMORY_DIRS_ERROR,
    MemoryScopeError,
    entry_is_link,
    project_tier_dir,
    project_tier_is_relinked,
    require_user_base,
    resolve_memory_scope_dir,
)
from memtomem.storage.sqlite_helpers import is_link_loop

# Runtime import (not TYPE_CHECKING): the alias must resolve for
# typing.get_type_hints(ContextBundle) — this is a public payload dataclass
# and reflection-based consumers may introspect it.
from memtomem.search.pipeline import ScoreScale, _comparison_path

PINNED_BLOCK_MAX_CHARS = 2_000
PINNED_TOTAL_MAX_CHARS = 6_000
CONTEXT_BUNDLE_MAX_CHARS = 12_000
_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SCOPE_RANK = {"user": 0, "project_shared": 1, "project_local": 2}


@dataclass(frozen=True, slots=True)
class PinnedBlock:
    block_id: str
    content: str
    scope: TargetScope
    source_path: Path
    description: str = ""
    priority: int = 0
    agent_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["source_path"] = str(self.source_path)
        return payload


@dataclass(frozen=True, slots=True)
class ContextBundle:
    pinned: tuple[PinnedBlock, ...]
    retrieved: tuple[dict[str, Any], ...]
    max_chars: int
    used_chars: int
    omitted_block_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    score_scale: ScoreScale | None = None
    reranker: str | None = None

    def __post_init__(self) -> None:
        # The scale/model pair invariant (established by RetrievalStats: the
        # pipeline stamps both together) holds for direct construction too —
        # an inconsistent pair is a caller bug, rejected loudly rather than
        # silently normalized at serialization.
        if self.reranker is not None and self.score_scale != "rerank":
            raise ValueError("reranker requires score_scale == 'rerank'")
        if self.score_scale == "rerank" and self.reranker is None:
            raise ValueError("score_scale == 'rerank' requires a reranker model id")

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pinned": [block.as_dict() for block in self.pinned],
            "retrieved": list(self.retrieved),
            "max_chars": self.max_chars,
            "used_chars": self.used_chars,
            "omitted_block_ids": list(self.omitted_block_ids),
            "warnings": list(self.warnings),
        }
        # The empty-retrieved omission is structural: an empty retrieval leg
        # carries no relevance scale, even if a caller stamped one.
        if self.retrieved and self.score_scale is not None:
            payload["score_scale"] = self.score_scale
            if self.reranker is not None:
                payload["reranker"] = self.reranker
        return payload


@dataclass(slots=True)
class _ContextWindowSelection:
    """Mutable schema-3 selection state for one matched result."""

    context: Any
    item: dict[str, Any]
    before: tuple[Any, ...]
    after: tuple[Any, ...]
    selected_before: list[Any] = field(default_factory=list)
    selected_after: list[Any] = field(default_factory=list)


def _validate_id(value: str, kind: str) -> str:
    if not _ID_RE.fullmatch(value) or value in {".", ".."}:
        raise ValueError(f"invalid {kind}: use letters, digits, '.', '_', or '-'")
    return value


def _split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise ValueError("Pinned Context file must start with YAML frontmatter")
    marker = text.find("\n---\n", 4)
    if marker < 0:
        raise ValueError("Pinned Context frontmatter is not terminated")
    metadata = yaml.safe_load(text[4:marker]) or {}
    if not isinstance(metadata, dict):
        raise ValueError("Pinned Context frontmatter must be a mapping")
    return metadata, text[marker + 5 :].rstrip("\n")


def _link_refusal(entry: str) -> str:
    """The mutation refusal for a project entry, named relative to the project root."""
    return (
        f"{entry} in this project is a link (or cannot be inspected); Pinned Context is "
        "not written or deleted through a link, and nothing was changed. Replace the link "
        "with a regular directory, or make the entry readable."
    )


def _is_loop_error(exc: OSError, tier: Path) -> bool:
    """Whether a read below ``tier`` failed because a link there loops.

    POSIX answers the loop ``ELOOP``; Windows answers ``EINVAL``, which it also
    gives for other things, so there the tier or its ``.memtomem`` must be a link
    as well (the rule ``tools/memory_writer.py`` uses for the same answer).
    """
    if exc.errno == errno.ELOOP:
        return True
    return exc.errno == errno.EINVAL and project_tier_is_relinked(tier)


class PinnedContextStore:
    def __init__(
        self,
        config: Mem2MemConfig,
        *,
        project_root: Path | None = None,
    ) -> None:
        self.config = config
        self.project_root = project_root.resolve() if project_root else None
        # Empty ``memory_dirs`` is a valid "index nothing" state (#1768):
        # the store constructs, reads skip the user tier, and only writes
        # that need the user-tier base refuse (via ``_base``).
        mdirs = config.indexing.memory_dirs
        # ``memory_dirs[0]`` kept verbatim on purpose — see below. Guard
        # registry: tests/test_user_base_derivation_guard.py.
        self._configured_user_base: Path | None = Path(mdirs[0]).expanduser() if mdirs else None
        self.user_base: Path | None = (
            self._configured_user_base.resolve() if self._configured_user_base is not None else None
        )
        # #2322: that base can be a *registered project tier* when
        # ``memory_dirs`` and ``project_memory_dirs`` overlap, and both of
        # ``set``'s gates key on the caller's declared ``scope`` — so a
        # ``scope="user"`` block would land in the git-tracked tier with
        # neither gate consulted about where it actually went.
        #
        # The refusal is remembered rather than raised, and the raw path is
        # kept, because reads must stay total: ``search_exclusion_roots`` and
        # the shadowing logic need to know where the user tier *is*, and
        # ``mem_context_compose`` answering with an internal error instead of
        # a bundle is the shape #1768 exists to prevent. The two *mutating*
        # methods refuse — ``set`` and ``delete`` — because removing bytes the
        # project committed is as much a change to the shared tier as adding
        # them; every read path is left alone.
        self._user_base_refusal: str | None = None
        if mdirs:
            try:
                require_user_base(mdirs, config.indexing.project_memory_dirs)
            except ConfigError as exc:
                self._user_base_refusal = str(exc)

    def _refuse_if_read_only(self, path: Path) -> None:
        """Refuse a pinned write whose destination is under a read-only root.

        Checked on the *resolved destination*, not on the declared scope, which
        is what the registered-root lists can and cannot tell us apart: a
        project tier is derived here (``_base`` → ``resolve_memory_scope_dir``)
        without that tier having to appear in ``project_memory_dirs``, so a
        configuration may protect ``<project>/.memtomem/memories.local`` while
        only its sibling is registered — disjoint roots, and a write straight
        into the protected one. Resolution also catches a symlink beneath the
        pinned directory.

        Only the two mutating methods call this, matching the #2322 rule above:
        reads must stay total, because ``mem_context_compose`` answering with an
        error instead of a bundle is the shape #1768 exists to prevent.
        """
        from memtomem.storage.sqlite_helpers import is_under_any_root

        roots = self.config.indexing.read_only_memory_dirs
        if is_under_any_root(path, roots):
            raise ConfigError(READ_ONLY_TARGET_DETAIL)

    def _base(self, scope: TargetScope) -> Path:
        if scope == "user":
            if self.user_base is None:
                raise ConfigError(EMPTY_MEMORY_DIRS_ERROR)
            return resolve_memory_scope_dir(scope, self.project_root, self.user_base) / "pinned"
        return resolve_memory_scope_dir(scope, self.project_root) / "pinned"

    def _read_base(self, scope: TargetScope) -> Path | None:
        """``_base`` for a read: a project tier that fails to resolve has no blocks (#3670).

        Python 3.12's ``resolve()`` raises ``RuntimeError`` for a symlink loop,
        naming the absolute path; 3.13+ returns a path instead of raising
        (for a tier that is a link to itself, its spelled path). Reads must
        stay total (#1768), so such a tier reads as empty. The user tier is
        not caught: it is the user's own layout, and ``__init__`` has already
        resolved it.
        """
        try:
            return self._base(scope)
        except (OSError, RuntimeError):
            if scope == "user":
                raise
            return None

    def _exclusion_root(self, scope: TargetScope) -> Path:
        if scope == "user":
            if self._configured_user_base is not None and is_link_loop(self._configured_user_base):
                return _comparison_path(self._configured_user_base / "pinned")
            return _comparison_path(self._base("user"))
        if self.project_root is None:
            raise MemoryScopeError(
                f"scope='{scope}' requires a registered project context "
                "(no project_memory_dirs entry covers the current cwd)."
            )
        # Resolve the spelled pinned root once via ``_comparison_path`` rather
        # than calling ``self._base(scope).resolve(...)`` (which would resolve
        # the tier twice and append an extra component on a loop like
        # ``memories.local -> memories.local/extra``, #3686).
        return _comparison_path(project_tier_dir(scope, self.project_root) / "pinned")

    def search_exclusion_roots(self) -> tuple[Path, ...]:
        """Return every in-scope pinned root, independent of parsing or shadowing.

        A project tier that fails to resolve gives its spelled root as the
        search pipeline compares it (``_comparison_path``, #3670).
        """
        scopes: tuple[TargetScope, ...] = (
            ("user", "project_shared", "project_local")
            if self.project_root is not None
            else ("user",)
        )
        return tuple(
            self._exclusion_root(scope)
            for scope in scopes
            if not (scope == "user" and self.user_base is None)
        )

    @staticmethod
    def _relative_path(block_id: str, agent_id: str | None) -> Path:
        """A block's file below a tier's ``pinned`` directory, ids validated."""
        block_id = _validate_id(block_id, "block id")
        if agent_id is not None:
            agent_id = _validate_id(agent_id, "agent id")
            return Path("agents") / agent_id / f"{block_id}.md"
        return Path("general") / f"{block_id}.md"

    def _mutation_path(self, scope: TargetScope, block_id: str, agent_id: str | None) -> Path:
        """Where ``set`` and ``delete`` act, refusing a project tier reached through a link.

        A project tier's directories live in the project's checkout, and a
        checkout can deliver any of them as a symbolic link. The block would
        then be written or removed wherever the link points. So for a project
        scope no entry from ``.memtomem`` down to the block file's parent
        directory may be a link or a junction. Each entry is asked directly
        instead of comparing resolved paths, which refuses a link that stays
        inside the tier as well.

        The block file itself is not asked about: the atomic writer replaces
        whatever is at that name, and ``unlink`` removes a link, not its
        target. The user tier is the user's own layout and is not judged.
        Nothing above the project root is asked about either. The check is
        made when the path is chosen; a link put there afterwards is not seen,
        except that a tier which then fails to resolve (Python 3.12 raises for
        a loop, naming the absolute path) gets the same refusal (#3670).
        Reads do not call this.
        """
        relative = self._relative_path(block_id, agent_id)
        root = self.project_root
        if scope in ("project_shared", "project_local") and root is not None:
            # Asked before ``_base`` resolves the tier: a link there is what
            # this refuses, and resolving a link that loops raises on its own.
            tier = project_tier_dir(scope, root)
            entries = [tier.parent, tier, tier / "pinned"]
            for part in relative.parent.parts:
                entries.append(entries[-1] / part)
            for entry in entries:
                if entry_is_link(entry):
                    raise ValueError(_link_refusal(entry.relative_to(root).as_posix()))
            try:
                return self._base(scope) / relative
            except (OSError, RuntimeError):
                # The exception names the absolute path; the refusal must not.
                raise ValueError(_link_refusal(tier.relative_to(root).as_posix())) from None
        return self._base(scope) / relative

    def set(
        self,
        block_id: str,
        content: str,
        *,
        scope: TargetScope = "user",
        agent_id: str | None = None,
        description: str = "",
        priority: int = 0,
        confirm_project_shared: bool = False,
        force_unsafe: bool = False,
        consent_surface: str = "pinned_context_set",
        consent_mechanism: str = "param",
    ) -> PinnedBlock:
        if len(content) > PINNED_BLOCK_MAX_CHARS:
            raise ValueError(f"Pinned Context block exceeds {PINNED_BLOCK_MAX_CHARS} characters")
        if scope == "project_shared" and not confirm_project_shared:
            raise ValueError("project_shared Pinned Context requires explicit confirmation")
        # #2322: both gates below key on the *declared* scope, so a
        # ``scope="user"`` write whose user-tier base is a registered project
        # tier would pass them and still land in that tier. There is no
        # consent to take here — the caller asked for the user tier — so the
        # write is refused. Reads are unaffected (see ``__init__``).
        if scope == "user" and self._user_base_refusal is not None:
            raise ConfigError(self._user_base_refusal)
        # ADR-0011 §5 Gate B consent (#2306). This library method is the only
        # gate on the path — the CLI and MCP surfaces forward the kwarg
        # without gating — so the consent is recorded here. The caller names
        # itself, because the point of the line is which surface took the
        # consent: recording a `mm pinned set --confirm-project-shared` as a
        # library parameter would lose both the surface and the mechanism.
        # Gate A below can still refuse: this records the consent, not the write.
        if scope == "project_shared":
            privacy.emit_project_shared_confirmation(
                surface=consent_surface,
                mechanism=consent_mechanism,
                audit_context={"block_id": block_id},
            )
        guard = privacy.enforce_write_guard(
            content + "\n" + description,
            surface="pinned_context_set",
            scope=scope,
            force_unsafe=force_unsafe,
        )
        if guard.decision not in {"pass", "bypassed"}:
            raise ValueError(f"Pinned Context blocked by {len(guard.hits)} privacy pattern(s)")
        path = self._mutation_path(scope, block_id, agent_id)
        metadata = {
            "id": block_id,
            "description": description,
            "priority": priority,
            "agent_id": agent_id,
        }
        frontmatter = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False).rstrip()
        self._refuse_if_read_only(path)
        atomic_write_text(path, f"---\n{frontmatter}\n---\n{content.rstrip()}\n")
        return PinnedBlock(
            block_id=block_id,
            content=content.rstrip(),
            scope=scope,
            source_path=path,
            description=description,
            priority=priority,
            agent_id=agent_id,
        )

    def get(
        self,
        block_id: str,
        *,
        scope: TargetScope = "user",
        agent_id: str | None = None,
    ) -> PinnedBlock | None:
        if scope == "user" and self.user_base is None:
            return None
        # Ids first: an invalid id is reported before anything about the scope.
        relative = self._relative_path(block_id, agent_id)
        base = self._read_base(scope)
        if base is None:
            return None
        path = base / relative
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            # 3.13+ returns a path for a looping tier instead of raising, and
            # the read through it fails; that tier holds no block either (#3670).
            if scope == "user" or self.project_root is None:
                raise
            if _is_loop_error(exc, project_tier_dir(scope, self.project_root)):
                return None
            raise
        metadata, content = _split_frontmatter(text)
        return PinnedBlock(
            block_id=str(metadata.get("id", block_id)),
            content=content,
            scope=scope,
            source_path=path,
            description=str(metadata.get("description", "")),
            priority=int(metadata.get("priority", 0)),
            agent_id=metadata.get("agent_id"),
        )

    def delete(
        self,
        block_id: str,
        *,
        scope: TargetScope = "user",
        agent_id: str | None = None,
        confirm_project_shared: bool = False,
        consent_surface: str = "pinned_context_delete",
        consent_mechanism: str = "param",
    ) -> bool:
        if scope == "project_shared" and not confirm_project_shared:
            raise ValueError("project_shared Pinned Context requires explicit confirmation")
        # #2322, same as ``set``: with an overlapping config a ``scope="user"``
        # delete resolves into a project tier and unlinks a block filed there.
        # For ``project_shared`` that is a block the project committed, removed
        # having asked nobody — removing shared bytes is a mutation of the
        # shared tier exactly as adding them is, which is why ``mem_delete``
        # takes a confirmation at all. For ``project_local`` the objection is
        # the tier itself: the caller asked for the user tier.
        if scope == "user" and self._user_base_refusal is not None:
            raise ConfigError(self._user_base_refusal)
        # ADR-0011 §5 Gate B consent (#2306) — see ``set``. The block may
        # already be gone (``missing_ok``); the consent still happened.
        if scope == "project_shared":
            privacy.emit_project_shared_confirmation(
                surface=consent_surface,
                mechanism=consent_mechanism,
                action="delete",
                audit_context={"block_id": block_id},
            )
        path = self._mutation_path(scope, block_id, agent_id)
        self._refuse_if_read_only(path)
        existed = path.exists()
        path.unlink(missing_ok=True)
        return existed

    def _read_scope(self, scope: TargetScope) -> list[PinnedBlock]:
        if scope == "user" and self.user_base is None:
            return []
        base = self._read_base(scope)
        if base is None:
            return []
        try:
            if not base.exists():
                return []
            paths = sorted(base.rglob("*.md"))
        except OSError:
            # A project tier that resolved but cannot be inspected or walked
            # (a loop below it, a directory that denies traversal) has no
            # blocks: reads stay total (#3670). The user tier keeps raising.
            if scope == "user":
                raise
            return []
        blocks: list[PinnedBlock] = []
        for path in paths:
            try:
                metadata, content = _split_frontmatter(path.read_text(encoding="utf-8"))
                blocks.append(
                    PinnedBlock(
                        block_id=str(metadata["id"]),
                        content=content,
                        scope=scope,
                        source_path=path,
                        description=str(metadata.get("description", "")),
                        priority=int(metadata.get("priority", 0)),
                        agent_id=metadata.get("agent_id"),
                    )
                )
            except (KeyError, TypeError, ValueError, OSError, yaml.YAMLError):
                continue
        return blocks

    def list(self, *, agent_id: str | None = None) -> list[PinnedBlock]:
        candidates: list[PinnedBlock] = []
        for scope in ("user", "project_shared", "project_local"):
            if scope != "user" and self.project_root is None:
                continue
            candidates.extend(self._read_scope(scope))
        applicable = [block for block in candidates if block.agent_id in {None, agent_id}]
        winners: dict[str, PinnedBlock] = {}
        for block in applicable:
            current = winners.get(block.block_id)
            block_rank = (1 if block.agent_id else 0, _SCOPE_RANK[block.scope])
            current_rank = (
                (1 if current.agent_id else 0, _SCOPE_RANK[current.scope]) if current else (-1, -1)
            )
            if block_rank > current_rank:
                winners[block.block_id] = block
        return sorted(winners.values(), key=lambda block: (-block.priority, block.block_id))


class ContextAssembler:
    def __init__(self, store: PinnedContextStore, search_pipeline: Any | None = None) -> None:
        self.store = store
        self.search_pipeline = search_pipeline

    async def compose(
        self,
        query: str | None = None,
        *,
        agent_id: str | None = None,
        max_chars: int = CONTEXT_BUNDLE_MAX_CHARS,
        top_k: int = 10,
        namespace: str | list[str] | None = None,
        context_window: int | None = None,
        rerank: bool | None = None,
    ) -> ContextBundle:
        pinned: list[PinnedBlock] = []
        omitted: list[str] = []
        used = 0
        pinned_budget = min(PINNED_TOTAL_MAX_CHARS, max_chars)
        for block in self.store.list(agent_id=agent_id):
            if used + len(block.content) > pinned_budget:
                omitted.append(block.block_id)
                continue
            pinned.append(block)
            used += len(block.content)

        retrieved: list[dict[str, Any]] = []
        score_scale: ScoreScale | None = None
        reranker: str | None = None
        if query and self.search_pipeline is not None and used < max_chars:
            results, stats = await self.search_pipeline.search(
                query=query,
                top_k=top_k,
                namespace=namespace,
                context_window=context_window,
                project_context_root=self.store.project_root,
                exclude_source_roots=self.store.search_exclusion_roots(),
                rerank=rerank,
            )
            # Preserve the schema-2 matched-hit budget before spending any
            # remaining capacity on schema-3 context windows.  This keeps
            # adjacent chunks additive and prevents a high-ranked hit's
            # neighbors from crowding out a lower-ranked hit.
            matched: list[tuple[Any, dict[str, Any]]] = []
            emitted_chunk_ids: set[str] = set()
            for result in results:
                content = result.chunk.content
                if used + len(content) > max_chars:
                    continue
                chunk_id = str(result.chunk.id)
                item: dict[str, Any] = {
                    "id": chunk_id,
                    "content": content,
                    "source": str(result.chunk.metadata.source_file),
                    "namespace": str(result.chunk.metadata.namespace),
                    "score": result.score,
                }
                used += len(content)
                retrieved.append(item)
                matched.append((result, item))
                emitted_chunk_ids.add(chunk_id)

            # Scale labels describe the retrieval leg as a whole; budget
            # truncation can empty `retrieved` even when the pipeline
            # returned hits, and an empty leg carries no scale to name.
            if retrieved:
                score_scale = stats.score_scale
                reranker = stats.reranker_model

            context_windows: list[_ContextWindowSelection] = []
            for result, item in matched:
                context = getattr(result, "context", None)
                if context is not None:
                    context_windows.append(
                        _ContextWindowSelection(
                            context=context,
                            item=item,
                            before=tuple(context.window_before),
                            after=tuple(context.window_after),
                        )
                    )

            max_distance = max(
                (max(len(window.before), len(window.after)) for window in context_windows),
                default=0,
            )
            # Allocate context globally by distance. Search rank breaks ties,
            # then the before side precedes the after side deterministically.
            for distance in range(max_distance):
                for window in context_windows:
                    candidates = (
                        (window.selected_before, window.before[-(distance + 1)])
                        if distance < len(window.before)
                        else None,
                        (window.selected_after, window.after[distance])
                        if distance < len(window.after)
                        else None,
                    )
                    for candidate in candidates:
                        if candidate is None:
                            continue
                        destination, chunk = candidate
                        chunk_id = str(chunk.id)
                        if chunk_id in emitted_chunk_ids:
                            continue
                        if used + len(chunk.content) <= max_chars:
                            destination.append(chunk)
                            used += len(chunk.content)
                            emitted_chunk_ids.add(chunk_id)

            for window in context_windows:
                if window.selected_before or window.selected_after:
                    window.item["context"] = {
                        "before": [
                            self._context_chunk_payload(chunk)
                            for chunk in reversed(window.selected_before)
                        ],
                        "after": [
                            self._context_chunk_payload(chunk) for chunk in window.selected_after
                        ],
                        "chunk_position": window.context.chunk_position,
                        "total_chunks_in_file": window.context.total_chunks_in_file,
                    }
        warnings = (
            ("Pinned Context blocks omitted because the character budget was exhausted",)
            if omitted
            else ()
        )
        return ContextBundle(
            pinned=tuple(pinned),
            retrieved=tuple(retrieved),
            max_chars=max_chars,
            used_chars=used,
            omitted_block_ids=tuple(omitted),
            warnings=warnings,
            score_scale=score_scale,
            reranker=reranker,
        )

    @staticmethod
    def _context_chunk_payload(chunk: Any) -> dict[str, str]:
        """Serialize one adjacent chunk without changing the matched-hit contract."""
        return {
            "id": str(chunk.id),
            "content": chunk.content,
            "source": str(chunk.metadata.source_file),
            "namespace": str(chunk.metadata.namespace),
        }
