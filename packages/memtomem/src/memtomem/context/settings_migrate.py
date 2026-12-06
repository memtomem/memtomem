"""Move memtomem-managed hook entries between settings tiers (ADR-0010 §4).

Companion module to :mod:`memtomem.context.settings_doctor`. The
detector reports tiers holding canonical-matched hook entries; this
module moves those entries from the source tier to the target tier.

Granularity is the **inner hook entry** (one ``{type, command, …}``
record under one ``(event, matcher)`` rule), not the whole rule. A
user who hand-authored a non-memtomem inner entry under the same
matcher keeps it where it is; only the canonical-signature-matched
entries move.

Write order is **target first, then source** (issue #872 acceptance
"`user → project_local` migration moves the entries cleanly"). If
target write succeeds but source write fails, the user sees a
transient cross-tier duplicate that the next ``settings-migrate`` run
heals idempotently — the target already has the entries, so target is
a no-op and source is then cleaned. If target write fails first, the
source is never touched.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

from memtomem.context._abandon import sync_is_abandoned
from memtomem.context._atomic import _file_lock, atomic_write_text
from memtomem.context.privacy_scan import raise_or_collect, scan_text_content
from memtomem.context.settings import (
    CANONICAL_SETTINGS_FILE,
    MalformedHookMatcher,
    MalformedHookMatcherError,
    _MALFORMED,
    _SETTINGS_LOCK_BUDGET_S,
    _find_nonstring_matchers,
    _lock_unavailable_warning,
    _moved_leg_warning,
    _normalize_matcher,
    _read_with_mtime,
    _rule_content_equal,
    _stamp_status_markers,
    resolve_scope_path,
    check_settings_alias,
    settings_lock_paths,
    settings_write_path,
)
from memtomem.context.settings_doctor import (
    HookSignature,
    _normalize_command,
    redact_signature_label,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MigrateMove:
    """One inner hook entry being moved from source to target.

    ``signature`` is the canonical-signature key used for matching.
    ``rule_to_write_at_target`` is the canonical ``{matcher, hooks}``
    rule that :func:`apply_migration` appends to target; the canonical
    inner shape (not the source-tier variant) is used so target ends
    up byte-clean. The three states a move can land in are decided by
    :func:`_classify_target` and surface here as a pair of booleans:

    * ``already_at_target=True``, ``conflict_at_target=False`` —
      target already carries an inner functionally equal to the
      canonical one (ownership marker fields ignored). Target write is
      skipped; source is still cleaned.
    * ``already_at_target=False``, ``conflict_at_target=False`` —
      target either has no rule under ``(event, matcher)`` or has one
      that we can extend safely. Target gets the canonical rule
      appended; source is cleaned.
    * ``conflict_at_target=True`` — target has a rule under
      ``(event, matcher)`` whose inner hooks differ from canonical
      (different ``timeout``, extra keys, or a wholly different
      command). ``apply`` does **not** write target (would create a
      same-matcher duplicate) and does **not** clean source (would
      leave target permanently drifted from the canonical contract).
      ``conflict_reason`` carries the human-readable explanation.
    """

    signature: HookSignature
    rule_to_write_at_target: dict
    already_at_target: bool
    conflict_at_target: bool = False
    conflict_reason: str = ""


@dataclass(frozen=True)
class MigratePlan:
    """The full set of moves for one source → target migration."""

    source_scope: str
    target_scope: str
    source_path: Path
    target_path: Path
    moves: tuple[MigrateMove, ...]
    #: The project root the two tiers were resolved against. Carried on
    #: the plan rather than passed alongside it so a future dispatcher
    #: inherits everything :func:`gate_a_scan` needs from one object.
    project_root: Path
    #: The file each tier's write lands on, read at plan time: the configured
    #: path, or the destination of a symlink at it (#3023). ``None`` means the
    #: configured path. The CLI host gate judges these, and
    #: :func:`apply_migration` aborts when either names a different file once
    #: its locks are held.
    source_write_path: Path | None = None
    target_write_path: Path | None = None

    @property
    def source_file(self) -> Path:
        """The file the source clean-up reads and writes."""
        return self.source_write_path or self.source_path

    @property
    def target_file(self) -> Path:
        """The file the target append reads and writes."""
        return self.target_write_path or self.target_path

    @property
    def is_noop(self) -> bool:
        """True when :func:`apply_migration` will write nothing.

        Two situations land here:

        * No moves at all — source has no canonical-matched entries.
        * Every move is a conflict — :attr:`applicable_moves` is empty,
          so apply writes nothing, but the user **does** have unresolved
          drift to surface. Callers that need to distinguish "genuinely
          nothing to do" from "all-conflict drift" should pair this
          property with a non-empty conflict check (the CLI does this
          at the ``--apply`` exit-1 gate).
        """
        return not self.applicable_moves

    @property
    def applicable_moves(self) -> tuple[MigrateMove, ...]:
        """Moves that will actually mutate disk on apply (no conflicts)."""
        return tuple(m for m in self.moves if not m.conflict_at_target)


@dataclass
class MigrateResult:
    """Outcome of an apply step."""

    plan: MigratePlan
    target_written: bool = False
    source_written: bool = False
    warnings: list[str] = field(default_factory=list)


# ── Planning ────────────────────────────────────────────────────────


def _safe_load_json_dict(path: Path) -> dict | None:
    """Read a settings.json file; ``None`` on missing / unreadable / non-dict.

    Self-contained dup of :func:`settings_doctor._load_settings_dict` so
    this module does not depend on that helper's private location.
    """
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _signature_for_inner(event: str, matcher: object, inner: dict) -> HookSignature | None:
    """Return the canonical signature for one inner hook entry, or None."""
    if not isinstance(inner, dict):
        return None
    matcher_norm = _normalize_matcher(matcher)
    if matcher_norm is None:
        return None
    command = _normalize_command(inner.get("command", ""))
    if not command:
        return None
    return HookSignature(
        event=event,
        matcher=matcher_norm,
        command_shape=command,
    )


def _index_canonical_inners(
    canonical_hooks: dict,
) -> dict[HookSignature, dict]:
    """Map canonical signature → the canonical inner hook entry (dict).

    The canonical entry is what gets appended to target on apply, so
    target ends up byte-clean rather than carrying the user's
    whitespace variant from source.
    """
    out: dict[HookSignature, dict] = {}
    if not isinstance(canonical_hooks, dict):
        return out
    for event, rules in canonical_hooks.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            matcher = rule.get("matcher", "")
            inner_list = rule.get("hooks", [])
            if not isinstance(inner_list, list):
                continue
            for inner in inner_list:
                sig = _signature_for_inner(event, matcher, inner)
                if sig is None:
                    continue
                out.setdefault(sig, inner)
    return out


def _target_rule_lookup(
    target_hooks: dict,
) -> dict[tuple[str, str], list[dict]]:
    """Index target rules by ``(event, matcher_normalized)``."""
    out: dict[tuple[str, str], list[dict]] = {}
    if not isinstance(target_hooks, dict):
        return out
    for event, rules in target_hooks.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            matcher = _normalize_matcher(rule.get("matcher", ""))
            if matcher is None:
                continue
            out.setdefault((event, matcher), []).append(rule)
    return out


def _classify_target(
    target_index: dict[tuple[str, str], list[dict]],
    sig: HookSignature,
    canonical_inner: dict,
) -> tuple[str, str]:
    """Classify how target relates to a canonical inner under ``(event, matcher)``.

    Three outcomes drive the planner:

    * ``("missing", "")`` — no rule under ``(event, matcher)`` exists at
      target. Safe: the canonical rule will be appended.
    * ``("exact", "")`` — a rule under ``(event, matcher)`` carries an
      inner functionally equal to ``canonical_inner``. Ownership marker
      fields are ignored so an ADR-0019-stamped target is not reported
      as drift. Safe: target write is skipped, source can still be
      cleaned (the canonical entry is already there).
    * ``("conflict", reason)`` — a rule under ``(event, matcher)``
      exists but **no** inner is functionally equal to ``canonical_inner``.
      Refuse: blindly appending the canonical rule would create a
      second same-matcher rule (Claude Code merges them additively, so
      both would fire); skipping target while cleaning source would
      drift away from the canonical contract since target has a
      different inner shape (e.g. different ``timeout`` or extra keys).
      The user resolves manually.

    The ``signature``-level command-shape match (used by the detector
    for "is this a memtomem-managed entry" classification) is too loose
    here: a same-command-but-different-timeout inner at target is a
    drift we must surface, not silently treat as already-present.
    """
    rules = target_index.get((sig.event, sig.matcher), [])
    if not rules:
        return ("missing", "")
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        for inner in rule.get("hooks", []):
            if isinstance(inner, dict) and _inner_content_equal(
                sig.matcher, inner, canonical_inner
            ):
                return ("exact", "")
    # Redacted here rather than at the display: this reason reaches the CLI
    # preview, the apply output and the JSON payload. Not escaped here — the
    # displays escape, and ``--json`` keeps the characters (#2477/#2478).
    label = redact_signature_label(sig)
    return (
        "conflict",
        (
            f"target tier already has a rule under '{label}' whose inner "
            f"hooks differ from the canonical entry. Resolve manually "
            f"(remove the conflicting rule, then re-run migrate) before "
            f"the source can be cleaned."
        ),
    )


def _inner_content_equal(matcher: str, target_inner: dict, canonical_inner: dict) -> bool:
    """Compare inner handlers using the shared ownership-marker semantics."""
    return _rule_content_equal(
        {"matcher": matcher, "hooks": [target_inner]},
        {"matcher": matcher, "hooks": [canonical_inner]},
    )


def _stamp_rule_for_target(event: str, rule: dict) -> dict:
    """Stamp one Claude/Codex-shaped rule before writing it to a target tier."""
    stamped = _stamp_status_markers({"hooks": {event: [rule]}})
    hooks = stamped.get("hooks", {})
    if not isinstance(hooks, dict):
        return rule
    rules = hooks.get(event, [])
    if not isinstance(rules, list) or not rules or not isinstance(rules[0], dict):
        return rule
    return rules[0]


def plan_migration(
    project_root: Path,
    *,
    source_scope: str,
    target_scope: str,
) -> MigratePlan:
    """Compute the set of moves for ``source → target`` (no I/O writes).

    The planner is read-only — it inspects the canonical source, the
    source tier, and the target tier, and returns a :class:`MigratePlan`
    whose ``moves`` describe each canonical-matched inner-hook entry in
    source and how it would land at target.

    Raises :class:`ValueError` when ``source_scope == target_scope`` or
    when their resolved paths point at the same file (symlink) — both
    are user errors, not no-ops; surface them loudly.
    """
    if source_scope == target_scope:
        raise ValueError(
            f"settings-migrate source and target scopes must differ; "
            f"got source={source_scope!r}, target={target_scope!r}."
        )

    source_path = resolve_scope_path(project_root, source_scope)
    target_path = resolve_scope_path(project_root, target_scope)
    try:
        if source_path.resolve(strict=False) == target_path.resolve(strict=False):
            raise ValueError(
                f"settings-migrate source and target resolve to the same "
                f"file ({source_path}); refusing to migrate in-place."
            )
    except (OSError, RuntimeError):
        pass
    # Both tiers' links are checked before anything else, even for a plan that
    # turns out to have nothing to move (#3023): an unreadable source link would
    # otherwise read as an empty source and report "0 entries", and a target
    # link found unwritable at apply would leave nothing to fall back on. A
    # ``SettingsLinkError`` is a ``ValueError``, which the CLI already reports
    # as a plan-time refusal.
    write_paths = {
        "source_write_path": settings_write_path(source_path),
        "target_write_path": settings_write_path(target_path),
    }
    if write_paths["source_write_path"] == write_paths["target_write_path"]:
        raise ValueError(
            f"settings-migrate source and target resolve to the same "
            f"file ({source_path}); refusing to migrate in-place."
        )
    # Neither tier may land on another settings file of the project: a tier
    # linked to the canonical would have the hook appended to the canonical,
    # or stripped from it by the source clean-up; one linked to the tracked
    # project_shared file would be written past that file's gates.
    check_settings_alias(source_path, write_paths["source_write_path"], project_root, source_scope)
    check_settings_alias(target_path, write_paths["target_write_path"], project_root, target_scope)

    canonical_path = project_root / CANONICAL_SETTINGS_FILE
    canonical = _safe_load_json_dict(canonical_path)
    # Read from the files just captured, so the moves describe the files the
    # apply will lock, recheck and write — not whatever the link names a moment
    # later.
    source = _safe_load_json_dict(write_paths["source_write_path"])
    target = _safe_load_json_dict(write_paths["target_write_path"])
    malformed: list[MalformedHookMatcher] = []
    if canonical is not None:
        malformed.extend(
            _find_nonstring_matchers(
                canonical.get("hooks", {}),
                source="canonical settings",
                path=canonical_path,
            )
        )
    if source is not None:
        malformed.extend(
            _find_nonstring_matchers(
                source.get("hooks", {}),
                source="source tier",
                tier=source_scope,
                path=source_path,
            )
        )
    if target is not None:
        malformed.extend(
            _find_nonstring_matchers(
                target.get("hooks", {}),
                source="destination tier",
                tier=target_scope,
                path=target_path,
            )
        )
    if malformed:
        raise MalformedHookMatcherError(malformed)

    canonical_inners = _index_canonical_inners(canonical.get("hooks", {}) if canonical else {})
    if not canonical_inners:
        return MigratePlan(
            source_scope=source_scope,
            target_scope=target_scope,
            source_path=source_path,
            target_path=target_path,
            moves=(),
            project_root=project_root,
            **write_paths,
        )

    if source is None:
        return MigratePlan(
            source_scope=source_scope,
            target_scope=target_scope,
            source_path=source_path,
            target_path=target_path,
            moves=(),
            project_root=project_root,
            **write_paths,
        )

    target_doc = target or {}
    target_index = _target_rule_lookup(target_doc.get("hooks", {}))

    # Walk source tier; for each inner entry whose signature is in
    # canonical_inners, build a MigrateMove. Multiple source inners
    # under the same (event, matcher) sharing one signature collapse
    # to one move (idempotent canonical contribution).
    source_hooks = source.get("hooks", {})
    seen_sigs: set[HookSignature] = set()
    moves: list[MigrateMove] = []
    if isinstance(source_hooks, dict):
        for event, rules in source_hooks.items():
            if not isinstance(event, str) or not isinstance(rules, list):
                continue
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                matcher = rule.get("matcher", "")
                inner_list = rule.get("hooks", [])
                if not isinstance(inner_list, list):
                    continue
                for inner in inner_list:
                    sig = _signature_for_inner(event, matcher, inner)
                    if sig is None or sig not in canonical_inners:
                        continue
                    if sig in seen_sigs:
                        continue
                    seen_sigs.add(sig)
                    canonical_inner = canonical_inners[sig]
                    rule_to_write = _stamp_rule_for_target(
                        sig.event,
                        {
                            "matcher": sig.matcher,
                            "hooks": [canonical_inner],
                        },
                    )
                    status, reason = _classify_target(target_index, sig, canonical_inner)
                    moves.append(
                        MigrateMove(
                            signature=sig,
                            rule_to_write_at_target=rule_to_write,
                            already_at_target=(status == "exact"),
                            conflict_at_target=(status == "conflict"),
                            conflict_reason=reason,
                        )
                    )

    return MigratePlan(
        source_scope=source_scope,
        target_scope=target_scope,
        source_path=source_path,
        target_path=target_path,
        moves=tuple(moves),
        project_root=project_root,
        **write_paths,
    )


# ── Gate A ──────────────────────────────────────────────────────────


def gate_a_scan(plan: MigratePlan, surface: str) -> None:
    """Scan the rules a ``project_shared`` **target** would receive.

    ADR-0011 §5 Gate A for this surface, and the sibling of
    :func:`memtomem.context.settings_copy.gate_a_scan`. Two differences
    from that sibling are deliberate:

    * **Target-tier-conditional, not unconditional.** ``settings-copy``
      always writes the destination's canonical ``.memtomem/settings.json``,
      which the destination repository tracks whatever tier was asked for,
      so every copy scans. A migration writes no canonical at all — it
      lands rules in one runtime tier file — so only a ``project_shared``
      target reaches a tracked file. Scanning the untracked tiers would
      add a refusal with no force valve where nothing is exposed.
    * **The source leg is never scanned**, in either direction. Moving a
      secret-bearing rule *out* of the shared tier is the remediation
      Gate A's own message prescribes; scanning the bytes being removed
      would refuse the fix and leave the secret where it is. Gate B still
      covers that leg, because a confirmation can be answered and a
      valve-less scan cannot.

    Every applicable move is scanned, including one the planner marked
    ``already_at_target``: :func:`apply_migration` re-classifies against
    the live target and an entry that drifted away between plan and apply
    becomes a write. Rules are grouped under their event exactly as they
    would be written, so several moves sharing one event all reach the
    scanner.

    Raises :class:`~memtomem.context.privacy_scan.PrivacyBlockedError`;
    surfaces translate (CLI → ``ClickException``).
    """
    if plan.target_scope != "project_shared":
        return
    applicable = plan.applicable_moves
    if not applicable:
        return

    by_event: dict[str, list[dict]] = {}
    for move in applicable:
        by_event.setdefault(move.signature.event, []).append(move.rule_to_write_at_target)
    fragment = json.dumps(by_event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    canonical_path = plan.project_root / CANONICAL_SETTINGS_FILE
    scan = scan_text_content(
        fragment,
        source_path=canonical_path,
        surface=surface,
        scope="project_shared",
        project_root=plan.project_root,
    )
    if scan.decision in ("blocked", "blocked_project_shared"):
        first = applicable[0].signature
        raise_or_collect(
            scan,
            scope="project_shared",
            kind="hook rule",
            artifact_name=f"{first.event}:{first.matcher}",
            remediation_hint=(
                f"Remove the secret from the hook rule in {canonical_path}, "
                f"then re-run the migration. There is no force valve: the "
                f"target tier ({plan.target_path}) is tracked by this "
                f"repository."
            ),
        )


# ── Apply ───────────────────────────────────────────────────────────


def _strip_source_inner_entries(
    source: dict,
    sigs: set[HookSignature],
) -> dict:
    """Return a new source dict with the matching inner entries dropped.

    Empty rules / events are pruned. Non-hooks top-level keys (e.g.
    ``permissions``) are preserved verbatim.
    """
    out = dict(source)
    hooks = source.get("hooks", {})
    if not isinstance(hooks, dict):
        return out

    new_hooks: dict[str, list] = {}
    for event, rules in hooks.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            new_hooks[event] = rules  # preserve unknown shape verbatim
            continue
        new_rules: list[dict] = []
        for rule in rules:
            if not isinstance(rule, dict):
                new_rules.append(rule)
                continue
            matcher = rule.get("matcher", "")
            inner_list = rule.get("hooks", [])
            if not isinstance(inner_list, list):
                new_rules.append(rule)
                continue
            kept_inners: list = []
            for inner in inner_list:
                sig = _signature_for_inner(event, matcher, inner)
                if sig is not None and sig in sigs:
                    continue
                kept_inners.append(inner)
            if not kept_inners and isinstance(inner_list, list) and inner_list:
                # Whole rule's inner hooks all moved out → drop the rule.
                continue
            new_rule = dict(rule)
            new_rule["hooks"] = kept_inners
            new_rules.append(new_rule)
        if new_rules:
            new_hooks[event] = new_rules
    out["hooks"] = new_hooks
    return out


def _add_target_rules(
    target: dict,
    moves_to_write: list[MigrateMove],
) -> dict:
    """Append canonical rules for the given moves to target's hooks record.

    Moves where ``already_at_target`` is True are skipped — target
    already carries an inner hook with the same ``command_shape`` under
    the same ``(event, matcher)``. We do **not** also dedupe on rule
    identity here because the rule we're adding is the canonical
    `{matcher, hooks: [canonical_inner]}` shape; the
    ``already_at_target`` check above guarantees we don't double-fire.
    """
    out = dict(target)
    hooks = dict(out.get("hooks", {})) if isinstance(out.get("hooks"), dict) else {}
    for move in moves_to_write:
        if move.already_at_target:
            continue
        event = move.signature.event
        existing = hooks.get(event, [])
        if not isinstance(existing, list):
            existing = []
        existing.append(move.rule_to_write_at_target)
        hooks[event] = existing
    out["hooks"] = hooks
    return out


def _write_json(path: Path, data: dict) -> None:
    """Atomic write matching :func:`memtomem.context.settings._write_json`.

    :func:`atomic_write_text` already ensures ``path.parent`` exists.
    """
    payload = json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    atomic_write_text(path, payload, mode=0o600)


def _canonical_inner_of(move: MigrateMove) -> dict:
    """Recover the canonical inner-hook dict from a move's target rule.

    ``rule_to_write_at_target`` is the stamped ``{matcher, hooks: [inner]}``
    rule; the single inner is what :func:`_classify_target` compares against
    the live target tier at apply time. Ownership-marker fields are ignored
    by that comparison (:func:`_inner_content_equal`), so the stamped inner
    classifies identically to the raw canonical one the planner used.
    """
    rule = move.rule_to_write_at_target
    if not isinstance(rule, dict):
        return {}
    inners = rule.get("hooks", [])
    if isinstance(inners, list) and inners and isinstance(inners[0], dict):
        return inners[0]
    return {}


def apply_migration(plan: MigratePlan, *, surface: str) -> MigrateResult:
    """Apply *plan* to disk.

    Write order: **target first, then source.** A crash between the two
    leaves the user with a transient duplicate that the next plan run
    detects and heals (idempotent — target's inner hook now matches the
    canonical signature, so it re-classifies as ``exact`` and only the
    source clean-up step runs).

    The plan's per-move ``already_at_target`` / ``conflict_at_target`` flags
    were frozen at *plan* time. ``apply`` therefore **re-reads and
    re-classifies** the target tier against the live file before writing
    (#1123 B4-3): between plan and apply the target can drift — another
    writer, a manual edit, or a second ``settings-migrate`` run. Trusting
    the stale flags would either append a canonical rule the target already
    grew (a same-matcher duplicate Claude Code fires twice) or write past a
    freshly introduced conflict. Re-classification closes that TOCTOU
    window so a separated dry-run → apply workflow stays sound.

    Drift discovered at apply time (a move that became a conflict) is
    refused per-move: the target is not appended to and the source entry is
    not cleaned, and a human-readable note is added to
    :attr:`MigrateResult.warnings` for the CLI to surface.

    Concurrency: the whole classify → target-write → source-clean transaction
    runs while holding BOTH tiers' sidecar ``_file_lock``\\ s — the same locks
    :func:`~memtomem.context.settings.generate_all_settings` takes for these
    exact files (issue #1123 B3-3) — acquired in sorted ``str(lock_path)``
    order (the pair-lock discipline of ``migrate._acquire_pair_lock``).
    Holding the pair, not one lock at a time, is load-bearing: the source
    clean-up is only valid while "the target carries the entry" stays true,
    and with sequential per-tier locking two opposite-direction applies
    starting from a duplicate state (both tiers carrying the entry, e.g.
    after a crash between the two writes) could each classify their target
    as ``exact`` and then each clean its own source — deleting the entry
    from BOTH tiers. Sorted acquisition cannot deadlock: every holder of
    these sidecars — the pair writers and ``generate_all_settings``, which
    holds a target's and its link destination's — takes them in one global
    order, sorted by their text (here through
    :func:`~memtomem.context.settings.settings_lock_paths`), so no wait cycle
    can form. A symlinked tier is read and written at the link's
    destination, so the link survives (#3023), and that destination's
    sidecar is taken too; with the locks held both links are read again, and
    one repointed since the plan, no longer writable through, or now landing
    on another settings file of the project stops the apply with nothing
    written. Acquisition shares one ``_SETTINGS_LOCK_BUDGET_S``
    budget across both locks (#1145 shape); on expiry the apply is refused
    with a warning instead of blocking forever. That budget bounds the
    *wait* only — an apply that holds the pair is on no deadline, so it does
    not by itself stop a write landing behind a caller that already gave up
    (see Abandonment below). The ``st_mtime_ns`` recheck
    before each write is the same second layer ``generate_all_settings``
    keeps: it catches a non-gateway direct disk edit that bypasses the
    sidecar lock entirely. A tier that exists but is not readable as a JSON
    object is refused loudly rather than treated as empty — rewriting it
    would destroy the user's file (the apply-side analogue of the sync
    engine's ``MalformedSettingsError`` contract).

    Abandonment: a caller that dispatched this through
    ``abandon_sync_on_exit`` can give up while it runs, and the lock budget
    bounds only the *wait*. Both checks below therefore sit **before the
    target write**: at entry and with both locks held. None sits between the
    two writes — target-first-then-source is the transaction whose interruption
    this function's whole locking discipline exists to survive, so once the
    target write lands the source clean-up must follow even for a caller that
    is gone; stopping in between is the duplicate state, and doing it under an
    abandoned pair-lock is how an entry ends up in both tiers or neither
    (#2247). Today every caller is synchronous (the CLI), which never enters
    the scope and so never sees a set flag; the checks are here so the first
    threaded dispatcher inherits the placement instead of choosing its own.

    ``surface`` names the caller for the ADR-0011 §5 Gate A audit record
    and is required for the same reason ``apply_hook_copy`` requires it:
    a scan attributed to the wrong surface is worse than one attributed to
    none. :func:`gate_a_scan` runs here rather than at the CLI so the first
    web or MCP dispatcher inherits it — the same argument the abandonment
    checks above make about their own placement.
    """
    result = MigrateResult(plan=plan)
    if plan.is_noop:
        return result

    retry_hint = "Re-run `mm context settings-migrate --apply` to retry."
    abandoned_warning = (
        "the migration was abandoned by its caller (request timeout or "
        "cancellation) before either tier was written; nothing was written. "
        f"{retry_hint}"
    )

    # Checked before any lock so an abandoned apply leaves no sidecar behind.
    if sync_is_abandoned():
        result.warnings.append(abandoned_warning)
        return result

    # Gate A before the first lock: an abandoned apply records no scan and
    # creates no sidecar, and a blocked one raises before either tier is
    # touched (the ``apply_hook_copy`` ordering).
    gate_a_scan(plan, surface)

    heal_hint = (
        "Re-run `mm context settings-migrate --apply` to finish the "
        "clean-up (the target already carries the entries)."
    )
    # One shared deadline for BOTH sidecar-lock acquisitions, so the whole
    # apply — not each tier — is bounded by ``_SETTINGS_LOCK_BUDGET_S``
    # (mirrors generate_all_settings; #1145 review shape).
    lock_deadline = time.monotonic() + _SETTINGS_LOCK_BUDGET_S

    def _lock_timeout() -> float:
        return max(0.0, lock_deadline - time.monotonic())

    # Every tier lock is held for the whole transaction, in sorted order
    # (see the docstring). ``settings_lock_paths`` dedupes a degenerate
    # same-sidecar spelling (plan_migration rejects same-path upstream, but a
    # symlinked alias could still collapse here — _file_lock does not nest).
    target_file = plan.target_file
    source_file = plan.source_file
    lock_paths = settings_lock_paths(
        (plan.target_path, target_file), (plan.source_path, source_file)
    )
    sigs_to_drop: set[HookSignature] = set()
    try:
        with ExitStack() as stack:
            for lock_path in lock_paths:
                try:
                    stack.enter_context(_file_lock(lock_path, timeout=_lock_timeout()))
                except TimeoutError:
                    raise
                except OSError:
                    logger.warning("settings lock %s unavailable", lock_path, exc_info=True)
                    result.warnings.append(
                        _lock_unavailable_warning((plan.target_path, plan.source_path), retry_hint)
                    )
                    return result

            # Waiting for the pair is the longest this apply can take, so it
            # is where a caller most plausibly gave up — and the last point
            # where stopping is safe (#2247). ``return`` releases both locks.
            if sync_is_abandoned():
                result.warnings.append(abandoned_warning)
                return result

            # The links, read again now that their sidecars are held.
            moved = _moved_leg_warning(
                (
                    (plan.target_path, target_file, plan.target_scope),
                    (plan.source_path, source_file, plan.source_scope),
                ),
                retry_hint,
                plan.project_root,
            )
            if moved is not None:
                result.warnings.append(moved)
                return result

            # --- Target read-modify-write -------------------------------
            # Re-read + re-classify the target against its current on-disk
            # state, deriving the write-set and the source-clean-set from the
            # LIVE target rather than the plan-time snapshot.
            target_raw, target_mtime_ns = _read_with_mtime(target_file)
            if target_raw is _MALFORMED:
                result.warnings.append(
                    f"{plan.target_path} is not valid JSON (or not a JSON "
                    f"object); refusing to rewrite it. Fix the file manually, "
                    f"then re-run `mm context settings-migrate --apply`."
                )
                return result
            target_existing: dict = target_raw if isinstance(target_raw, dict) else {}

            # Pin both live tier documents before the first write. A matcher
            # that drifted to a non-string must reject the whole migration;
            # otherwise target-first ordering could add a match-all hook and
            # source cleanup could erase the malformed rule.
            source_raw, source_mtime_ns = _read_with_mtime(source_file)
            malformed = _find_nonstring_matchers(
                target_existing.get("hooks", {}),
                source="destination tier",
                tier=plan.target_scope,
                path=plan.target_path,
            )
            if isinstance(source_raw, dict):
                malformed.extend(
                    _find_nonstring_matchers(
                        source_raw.get("hooks", {}),
                        source="source tier",
                        tier=plan.source_scope,
                        path=plan.source_path,
                    )
                )
            if malformed:
                result.warnings.append(str(MalformedHookMatcherError(malformed)))
                return result

            target_index = _target_rule_lookup(target_existing.get("hooks", {}))

            moves_to_write: list[MigrateMove] = []
            for move in plan.applicable_moves:
                status, reason = _classify_target(
                    target_index, move.signature, _canonical_inner_of(move)
                )
                if status == "conflict":
                    # Drift introduced after planning: refuse this move.
                    # Appending would duplicate the matcher; cleaning source
                    # would leave the target permanently drifted from the
                    # canonical contract.
                    result.warnings.append(reason)
                    continue
                if status == "missing":
                    # No rule under (event, matcher) at target → append it.
                    moves_to_write.append(move)
                # status == "exact": target already carries the canonical
                # inner — skip the append, but still drop the now-redundant
                # source entry.
                sigs_to_drop.add(move.signature)

            # Target mtime recheck (second layer, like generate_all_settings
            # Step 3): catches a direct disk edit that bypassed the sidecar
            # lock during classification. It must run before we mutate EITHER
            # file — i.e. whenever ``sigs_to_drop`` is non-empty, not only when
            # ``moves_to_write`` is. The all-"exact" batch writes nothing to
            # the target but still drops the now-redundant entries from the
            # source, and cleaning the source is only valid while the target
            # provably still carries them. A stale target snapshot here would
            # let the source entry be deleted while the target no longer holds
            # it — the entry irrecoverably lost from BOTH tiers (no
            # staging/backup). Pre-fix this guard lived inside ``if
            # moves_to_write:`` and was skipped whenever every applicable move
            # re-classified to "exact".
            #
            # Compare against the missing-file sentinel ``0`` (the
            # ``_read_with_mtime`` convention), NOT a bare ``is_file()`` guard:
            # a concurrent DELETE of the target (mtime → 0) is just as much an
            # external change as an edit, and on the all-"exact" path a bare
            # ``is_file()`` check would skip the abort and clean the source
            # against a target that no longer exists.
            current_target_mtime_ns = target_file.stat().st_mtime_ns if target_file.is_file() else 0
            if sigs_to_drop and current_target_mtime_ns != target_mtime_ns:
                result.warnings.append(
                    f"{plan.target_path} was modified by another process "
                    f"during apply; nothing was written. {retry_hint}"
                )
                return result

            # The reads and re-classification above can take long enough for
            # the caller to give up in between, so re-check rather than trust
            # the post-lock answer. This is the LAST suppression point: past
            # it the target write and the source clean-up are one transaction
            # (#2247).
            if sync_is_abandoned():
                result.warnings.append(abandoned_warning)
                return result

            if moves_to_write:
                # ``already_at_target`` is forced False so _add_target_rules
                # appends every move we decided to write — including a
                # plan-time "already" move that re-classified to "missing"
                # because the target lost the entry between plan and apply.
                target_merged = _add_target_rules(
                    target_existing,
                    [replace(m, already_at_target=False) for m in moves_to_write],
                )
                _write_json(target_file, target_merged)
                result.target_written = True

            # --- Source clean-up (target state still pinned by our locks) -
            if not sigs_to_drop:
                return result
            if source_raw is None:
                # Source vanished between plan and apply (rare). Source is
                # already clean from this command's POV; leave as-is.
                return result
            if source_raw is _MALFORMED:
                result.warnings.append(
                    f"{plan.source_path} is not valid JSON (or not a JSON "
                    f"object); the migrated entries were not cleaned from it. "
                    f"Fix the file manually, then re-run "
                    f"`mm context settings-migrate --apply`."
                )
                return result
            source_existing: dict = source_raw  # type: ignore[assignment]

            source_new = _strip_source_inner_entries(source_existing, sigs_to_drop)
            if source_new != source_existing:
                # Same second-layer mtime recheck as the target write above.
                if source_file.is_file() and source_file.stat().st_mtime_ns != source_mtime_ns:
                    result.warnings.append(
                        f"{plan.source_path} was modified by another process "
                        f"during apply; the source was not cleaned. {heal_hint}"
                    )
                    return result
                _write_json(source_file, source_new)
                result.source_written = True
    except TimeoutError:
        result.warnings.append(
            f"another process held a settings tier lock past the "
            f"{_SETTINGS_LOCK_BUDGET_S:g}s acquisition budget "
            f"({plan.target_path} / {plan.source_path}); nothing was written. "
            f"{retry_hint}"
        )

    return result


# ── Reporting ───────────────────────────────────────────────────────


def format_plan_summary(plan: MigratePlan) -> str:
    """One-line summary used by the CLI summary footer."""
    if not plan.moves:
        return "0 entries to migrate (source is already clean)."
    moves_apply = sum(1 for m in plan.moves if not m.conflict_at_target)
    moves_already = sum(1 for m in plan.moves if m.already_at_target and not m.conflict_at_target)
    moves_conflict = sum(1 for m in plan.moves if m.conflict_at_target)
    parts: list[str] = []
    fresh = moves_apply - moves_already
    if fresh:
        parts.append(f"{fresh} to add at target")
    if moves_already:
        parts.append(f"{moves_already} already at target (source clean-up only)")
    if moves_conflict:
        parts.append(f"{moves_conflict} skipped (conflict)")
    return ", ".join(parts) if parts else "0 entries to migrate."


__all__ = [
    "MigrateMove",
    "MigratePlan",
    "MigrateResult",
    "apply_migration",
    "format_plan_summary",
    "gate_a_scan",
    "plan_migration",
]
