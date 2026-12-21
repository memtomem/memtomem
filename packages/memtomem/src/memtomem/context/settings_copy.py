"""Cross-project per-hook copy for settings hooks (#1281, campaign #1270 A-11).

:mod:`memtomem.context.settings_migrate` moves canonical-matched hook
entries between tiers of ONE project; this module copies ONE
canonical-matched inner hook entry from a source project into another
project. It is deliberately a separate mechanism from the artifact
transfer engine (ADR-0023 support matrix: settings hooks are not
``{kind}/{name}`` artifacts).

Durability contract (the load-bearing design decision): a stamped
(memtomem-owned) rule that is NOT in the destination project's canonical
``.memtomem/settings.json`` is garbage-collected by that project's next
settings sync (``_merge_hooks_record`` drops owned rules with no matching
contribution — ADR-0019). A tier-only copy would therefore self-destruct.
The copy writes TWO files at the destination, canonical first:

1. ``<dst>/.memtomem/settings.json`` — the inner entry verbatim from the
   source canonical (canonical is the pre-stamp domain; sync stamps at
   fan-out). This makes the destination's syncs own and maintain the rule.
2. the destination-tier Claude settings file
   (``resolve_scope_path(dst_root, dst_scope)``) — the stamped rule
   (ADR-0019 marker), so the hook is live immediately without a sync run.

Canonical-first ordering is self-healing: a crash between the writes
leaves the canonical in place; a re-run classifies it ``exact`` and
completes the tier leg. Codex/Gemini/Kimi runtime fan-out is NOT
generated — the result carries ``needs_sync`` plus the exact follow-up
sync command (the destination project's sync materializes the entry for
every other runtime). The companion fix that makes the tier leg sound —
``generate_all_settings`` re-reading the canonical under the per-target
lock — rides the same change set; without it a sync holding a stale
canonical could prune the freshly stamped rule.

Gate A runs unconditionally with ``scope="project_shared"`` hardcoded:
``.memtomem/settings.json`` is git-tracked regardless of the destination
tier, so every copy lands content in the destination repo's history (the
``promote_target_rule`` precedent — keying the scan on the tier would
skip-warn exactly the private-tier cases the gate exists for). The scan
covers the canonical fragment; the stamped tier rule differs only by the
constant ``statusMessage`` marker prefix, so one scan covers both legs.

Classification reuses the settings-migrate semantics per leg —
``already_*`` is a no-op, a conflict never duplicates a matcher — with
one cross-leg rule: a CANONICAL conflict skips both legs (writing only
the tier rule would set up the destination's own sync to replace it with
the conflicting canonical version, silently evaporating the copy), while
a TIER conflict still writes the canonical leg (the definition is
durable; the destination's next sync surfaces the tier conflict through
the established ownership-merge warnings).
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from memtomem._runtime_paths import _hint_quote
from memtomem.context._abandon import sync_is_abandoned
from memtomem.context._atomic import _file_lock
from memtomem.context.privacy_scan import raise_or_collect, scan_text_content
from memtomem.context.settings import (
    CANONICAL_SETTINGS_FILE,
    MalformedHookMatcher,
    MalformedHookMatcherError,
    _MALFORMED,
    _SETTINGS_LOCK_BUDGET_S,
    _find_nonstring_matchers,
    _is_under_project_root,
    _normalize_matcher,
    _read_with_mtime,
    _lock_unavailable_warning,
    _moved_leg_warning,
    _rule_content_equal,
    _same_directory,
    check_settings_alias,
    settings_lock_paths,
    settings_write_path,
)
from memtomem.context.settings import (
    resolve_scope_path as _resolve_tier_path,
)
from memtomem.context.error_redact import redact_secret_value
from memtomem.context.settings_doctor import (
    ALL_SCOPES,
    HookSignature,
    _normalize_command,
    redact_signature_label,
)
from memtomem.context.settings_migrate import (
    _safe_load_json_dict,
    _signature_for_inner,
    _stamp_rule_for_target,
    _write_json,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AmbiguousHookSelectorError",
    "HookCopyPlan",
    "HookCopyResult",
    "HookNotFoundError",
    "LegState",
    "apply_hook_copy",
    "format_copy_summary",
    "gate_a_scan",
    "plan_hook_copy",
]


class HookNotFoundError(ValueError):
    """The selector matched no canonical inner hook entry at the source."""


class AmbiguousHookSelectorError(ValueError):
    """The selector matched more than one canonical inner hook entry."""


#: Per-leg classification. ``missing`` → the leg will be written;
#: ``exact`` → functionally equal entry already present (no-op);
#: ``conflict`` → a different entry holds the ``(event, matcher)`` slot.
LegState = Literal["missing", "exact", "conflict"]


@dataclass(frozen=True)
class HookCopyPlan:
    """One source hook entry and how it would land at the destination.

    Leg states are computed lock-free at plan time for preview;
    :func:`apply_hook_copy` re-reads and re-classifies both destination
    files under their sidecar locks before writing (the settings-migrate
    TOCTOU discipline), so a separated dry-run → apply workflow stays
    sound. ``canonical_inner`` is the source canonical's inner entry
    verbatim — the copied content is frozen at plan time (the
    settings-migrate ``rule_to_write_at_target`` precedent).
    """

    src_project_root: Path
    dst_project_root: Path
    dst_scope: str
    src_canonical_path: Path
    dst_canonical_path: Path
    dst_target_path: Path
    signature: HookSignature
    canonical_inner: dict
    rule_for_canonical: dict
    rule_for_target: dict
    canonical_state: LegState
    canonical_reason: str
    target_state: LegState
    target_reason: str
    #: The file each leg's write lands on, read at plan time: the configured
    #: path, or the destination of a symlink at it (#3023). ``None`` means the
    #: configured path. The host gates judge these, and :func:`apply_hook_copy`
    #: aborts when either leg names a different file once its locks are held.
    dst_canonical_write_path: Path | None = None
    dst_target_write_path: Path | None = None

    @property
    def canonical_write_path(self) -> Path:
        return self.dst_canonical_write_path or self.dst_canonical_path

    @property
    def target_write_path(self) -> Path:
        return self.dst_target_write_path or self.dst_target_path

    @property
    def host_write_paths(self) -> dict[Path, Path]:
        """Pending legs whose write lands outside the destination project.

        Configured path → write path. Judged on the write path, as the sync
        judges its targets: a user-tier file linked into the destination project
        is not a host write, and a project-tier file or canonical linked into
        HOME is. Both surfaces gate on this one property, so the CLI prompt and
        the web envelope cannot disagree on which files leave the project, and
        approval is given for exactly these write paths.
        """
        legs = (
            (self.pending_canonical_write, self.dst_canonical_path, self.canonical_write_path),
            (self.pending_target_write, self.dst_target_path, self.target_write_path),
        )
        return {
            configured: write_path
            for pending, configured, write_path in legs
            if pending and not _is_under_project_root(write_path, self.dst_project_root)
        }

    @property
    def label(self) -> str:
        """Human ``event:matcher`` label (event alone for empty matchers)."""
        sig = self.signature
        return f"{sig.event}:{sig.matcher}" if sig.matcher else sig.event

    @property
    def is_noop(self) -> bool:
        """Both legs already carry the entry — nothing to write."""
        return self.canonical_state == "exact" and self.target_state == "exact"

    @property
    def has_conflict(self) -> bool:
        return self.canonical_state == "conflict" or self.target_state == "conflict"

    @property
    def pending_canonical_write(self) -> bool:
        """The canonical leg would write — drives the git-tracked-write gate."""
        return self.canonical_state == "missing"

    @property
    def pending_target_write(self) -> bool:
        """The tier leg would write.

        A canonical conflict blocks BOTH legs in :func:`apply_hook_copy`,
        so a pending tier write requires a non-conflicted canonical.
        Surfaces key their consent gates on these two properties (the
        no-op-never-prompts contract): the CLI's ``--confirm-project-shared``
        / host-write prompt and the web route's ``confirm_project_shared``
        / ``allow_host_writes`` envelopes must agree on what is pending.
        """
        return self.canonical_state != "conflict" and self.target_state == "missing"


@dataclass
class HookCopyResult:
    """Outcome of one apply step."""

    plan: HookCopyPlan
    canonical_written: bool = False
    target_written: bool = False
    canonical_already: bool = False
    target_already: bool = False
    warnings: list[str] = field(default_factory=list)
    needs_sync: bool = True
    sync_command: str = ""


def _sync_followup_command(dst_root: Path, dst_scope: str) -> str:
    """Exact follow-up sync command for the non-Claude runtime fan-out.

    Always ``cd``-prefixed — settings contributions are project-anchored
    even for the user tier (unlike artifact user-tier sync), and a
    single-project cross-cwd sync selector does not exist (A-9 shipped
    only ``--all-projects``). ``--scope`` is pinned because the bare
    command resolves the tier from ``hooks.target_scope`` and would sync
    a different file for a non-default destination tier.

    The path is quoted with :func:`~memtomem._runtime_paths._hint_quote`, not
    :func:`shlex.quote`: the command is printed to a terminal and meant to be
    pasted, and ``shlex.quote`` keeps a control character in the path as the
    raw byte. ``_hint_quote`` is ``shlex.quote`` for any printable path and an
    ANSI-C ``$'...'`` form otherwise — display-safe, and still the same path
    when pasted (#2477).
    """
    return f"cd {_hint_quote(dst_root)} && mm context sync --include=settings --scope {dst_scope}"


# ── Selection (source side) ─────────────────────────────────────────


def _iter_canonical_candidates(
    canonical_hooks: dict,
    event: str,
    matcher_norm: str,
) -> list[tuple[HookSignature, dict]]:
    """Unique-signature inner entries under ``(event, matcher)`` in source order."""
    out: list[tuple[HookSignature, dict]] = []
    seen: set[HookSignature] = set()
    rules = canonical_hooks.get(event, [])
    if not isinstance(rules, list):
        return out
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_matcher = _normalize_matcher(rule.get("matcher", ""))
        if rule_matcher is None or rule_matcher != matcher_norm:
            continue
        inner_list = rule.get("hooks", [])
        if not isinstance(inner_list, list):
            continue
        for inner in inner_list:
            sig = _signature_for_inner(event, rule.get("matcher", ""), inner)
            if sig is None or sig in seen:
                continue
            seen.add(sig)
            out.append((sig, inner))
    return out


def _available_labels(canonical_hooks: dict) -> list[str]:
    """All ``event:matcher`` labels carrying at least one signed inner entry."""
    labels: list[str] = []
    seen: set[tuple[str, str]] = set()
    if not isinstance(canonical_hooks, dict):
        return labels
    for event, rules in canonical_hooks.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            matcher = _normalize_matcher(rule.get("matcher", ""))
            if matcher is None:
                continue
            inner_list = rule.get("hooks", [])
            if not isinstance(inner_list, list):
                continue
            if not any(
                _signature_for_inner(event, matcher, inner) is not None for inner in inner_list
            ):
                continue
            key = (event, matcher)
            if key in seen:
                continue
            seen.add(key)
            labels.append(f"{event}:{matcher}" if matcher else event)
    return labels


# ── Classification (destination side) ───────────────────────────────


def _rule_inner_commands(rules: list[dict]) -> list[str]:
    """Normalized command previews of every inner entry in *rules*."""
    out: list[str] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        for inner in rule.get("hooks", []):
            if not isinstance(inner, dict):
                continue
            command = _normalize_command(inner.get("command", ""))
            if command:
                out.append(command)
    return out


def _classify_leg(
    doc: dict,
    sig: HookSignature,
    canonical_inner: dict,
    *,
    leg: str,
) -> tuple[LegState, str]:
    """Classify how one destination document relates to the copied entry.

    Same three-state semantics as ``settings_migrate._classify_target``
    (ownership-marker fields ignored via ``_rule_content_equal``), but the
    conflict reason NAMES the colliding entry — the issue's acceptance
    criterion — instead of the migrate-specific remediation prose.
    """
    hooks = doc.get("hooks", {})
    if not isinstance(hooks, dict):
        # Structurally unusable hooks value — surfaced by the caller as a
        # malformed-leg refusal before classification is attempted.
        return ("conflict", f"{leg} 'hooks' is not a record keyed by event name")
    rules = hooks.get(sig.event, [])
    if not isinstance(rules, list):
        # Event names are dict keys read out of the destination's settings
        # file, so this branch redacts like the collision branch below.
        return (
            "conflict",
            f"{leg} 'hooks.{redact_secret_value(sig.event)}' is not a list of rules",
        )
    same_matcher: list[dict] = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        matcher = _normalize_matcher(rule.get("matcher", ""))
        if matcher is not None and matcher == sig.matcher:
            same_matcher.append(rule)
    if not same_matcher:
        return ("missing", "")
    for rule in same_matcher:
        for inner in rule.get("hooks", []):
            if isinstance(inner, dict) and _rule_content_equal(
                {"matcher": sig.matcher, "hooks": [inner]},
                {"matcher": sig.matcher, "hooks": [canonical_inner]},
            ):
                return ("exact", "")
    # The label and the colliding commands both come out of settings files —
    # the destination's, which this project never wrote. Redact before the
    # reason is built, so every consumer of it agrees; escaping is left to the
    # display, because this reason also reaches ``--json`` (#2477/#2478).
    label = redact_signature_label(sig)
    # Producers redact and leave escaping to the display, with one exception
    # that predates #2477: a command preview is ``repr()``-quoted so several
    # commands stay delimited. ``repr`` also spells control characters as
    # ``\xNN`` text, so this preview reaches ``--json`` already escaped. The
    # two selector-error listings in ``plan_hook_copy`` use the same ``repr``
    # but have no JSON form: the CLI prints them to stderr. Kept for
    # byte-for-byte continuity of these messages; a new producer does not get
    # the same latitude.
    colliding = _rule_inner_commands(same_matcher)
    preview = (
        "; ".join(repr(redact_secret_value(c)) for c in colliding[:3])
        if colliding
        else "no command entries"
    )
    return (
        "conflict",
        (
            f"{leg} already has a rule under '{label}' whose inner hooks "
            f"differ from the copied entry (existing: {preview}). Resolve "
            f"manually, then re-run the copy — a same-matcher duplicate "
            f"would fire twice."
        ),
    )


def _append_rule(doc: dict, event: str, rule: dict) -> dict:
    """Return a copy of *doc* with *rule* appended under ``hooks[event]``.

    Callers guarantee (via :func:`_classify_leg`) that ``hooks`` is a
    record and ``hooks[event]`` is absent or a list — a malformed shape
    classifies as a conflict-grade refusal and never reaches the append,
    so this helper never coerces (the ``MalformedSettingsError`` lesson:
    coercing destroys the user's hook configuration).
    """
    out = dict(doc)
    hooks = dict(out.get("hooks", {})) if isinstance(out.get("hooks"), dict) else {}
    existing = hooks.get(event, [])
    rules = list(existing) if isinstance(existing, list) else []
    rules.append(rule)
    hooks[event] = rules
    out["hooks"] = hooks
    return out


# ── Gate A ──────────────────────────────────────────────────────────


def gate_a_scan(plan: HookCopyPlan, surface: str) -> None:
    """Scan the exact canonical fragment the copy would write (always).

    ``scope="project_shared"`` is hardcoded — the destination canonical
    ``.memtomem/settings.json`` is git-tracked regardless of the
    destination tier (``promote_target_rule`` precedent). Raises
    :class:`memtomem.context.privacy_scan.PrivacyBlockedError` on a hit;
    surfaces translate (CLI → ClickException, web → HTTP 422 string).
    """
    fragment = json.dumps(
        {plan.signature.event: [plan.rule_for_canonical]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    scan = scan_text_content(
        fragment,
        source_path=plan.src_canonical_path,
        surface=surface,
        scope="project_shared",
        project_root=plan.dst_project_root,
    )
    if scan.decision in ("blocked", "blocked_project_shared"):
        raise_or_collect(
            scan,
            scope="project_shared",
            kind="hook rule",
            artifact_name=plan.label,
            remediation_hint=(
                f"Remove the secret from the hook rule in "
                f"{plan.src_canonical_path}, then re-run the copy. There is "
                f"no force valve: the destination canonical "
                f"({plan.dst_canonical_path}) is git-tracked for every "
                f"destination tier."
            ),
        )


# ── Planning ────────────────────────────────────────────────────────


def _file_matcher_findings(
    path: Path,
    *,
    source: str,
    tier: str | None = None,
    read_path: Path | None = None,
) -> list[MalformedHookMatcher]:
    """Return matcher findings from a readable JSON-object settings file.

    *read_path* is the file actually read — a symlinked leg's destination as
    the plan captured it (#3023); findings still name the configured *path*.
    """
    read_path = read_path or path
    if not read_path.is_file():
        return []
    doc = _safe_load_json_dict(read_path)
    if doc is None:
        return []
    return _find_nonstring_matchers(
        doc.get("hooks", {}),
        source=source,
        tier=tier,
        path=path,
    )


def plan_hook_copy(
    src_project_root: Path,
    *,
    event: str,
    matcher: str,
    dst_project_root: Path,
    dst_scope: str,
    hook_command: str | None = None,
) -> HookCopyPlan:
    """Resolve the selector at the source and classify the destination legs.

    Read-only. Raises:

    * :class:`HookNotFoundError` — source canonical missing/has no
      signed entry under ``(event, matcher)`` (message lists the
      available labels), or the ``hook_command`` filter eliminated every
      candidate (message lists the commands under the matcher).
    * :class:`AmbiguousHookSelectorError` — more than one signed entry
      under ``(event, matcher)`` and no/too-loose ``hook_command``
      (message lists the candidate command previews).
    * :class:`ValueError` — unknown ``dst_scope``, or source and
      destination resolve to the same project (settings-migrate's
      territory).
    """
    if dst_scope not in ALL_SCOPES:
        raise ValueError(f"unknown destination tier: {dst_scope!r} (use one of {ALL_SCOPES})")

    src_root = src_project_root.expanduser().resolve()
    dst_root = dst_project_root.expanduser().resolve()
    if src_root == dst_root or _same_directory(src_root, dst_root):
        raise ValueError(
            "source and destination are the same project; cross-tier moves "
            "within one project are `mm context settings-migrate`'s job, and "
            "fan-out is `mm context sync --include=settings`'s."
        )

    src_canonical_path = src_root / CANONICAL_SETTINGS_FILE
    canonical = _safe_load_json_dict(src_canonical_path)
    if canonical is None:
        raise HookNotFoundError(
            f"source project has no readable canonical settings "
            f"({src_canonical_path}); nothing to copy from."
        )
    canonical_hooks = canonical.get("hooks", {})
    if not isinstance(canonical_hooks, dict):
        canonical_hooks = {}

    dst_canonical_path = dst_root / CANONICAL_SETTINGS_FILE
    dst_target_path = _resolve_tier_path(dst_root, dst_scope)
    # Both legs' links are checked here, before anything is written (#3023):
    # a tier link found unwritable after the canonical was written would leave
    # a canonical-only copy. A ``SettingsLinkError`` is a ``ValueError``, which
    # every surface already reports as a plan-time refusal.
    canonical_write_path = settings_write_path(dst_canonical_path)
    target_write_path = settings_write_path(dst_target_path)
    # Neither leg may land on another settings file of the destination: the
    # tier on the canonical would merge two payloads into one file, and a
    # private tier on the tracked project_shared file would skip its gates.
    check_settings_alias(dst_canonical_path, canonical_write_path, dst_root, "canonical")
    check_settings_alias(dst_target_path, target_write_path, dst_root, dst_scope)
    malformed = _find_nonstring_matchers(
        canonical_hooks,
        source="source canonical settings",
        path=src_canonical_path,
    )
    malformed.extend(
        _file_matcher_findings(
            dst_canonical_path,
            source="destination canonical settings",
            read_path=canonical_write_path,
        )
    )
    malformed.extend(
        _file_matcher_findings(
            dst_target_path,
            source="destination tier",
            tier=dst_scope,
            read_path=target_write_path,
        )
    )
    if malformed:
        raise MalformedHookMatcherError(malformed)

    matcher_norm = _normalize_matcher(matcher)
    if matcher_norm is None:
        raise ValueError("hook matcher selector must be a string")
    candidates = _iter_canonical_candidates(canonical_hooks, event, matcher_norm)
    if not candidates:
        # The available labels come from the canonical file, not from what
        # the caller typed, so they are redacted like every other quoted
        # settings value. ``_available_labels`` itself stays raw: it is a
        # data helper, and only this listing is a display.
        labels = [redact_secret_value(label) for label in _available_labels(canonical_hooks)]
        listing = "; available: " + ", ".join(labels) if labels else "; the canonical has no hooks"
        label = f"{event}:{matcher_norm}" if matcher_norm else event
        raise HookNotFoundError(
            f"no canonical-matched hook entry under '{label}' in {src_canonical_path}{listing}."
        )
    if hook_command is not None:
        narrowed = [(s, i) for s, i in candidates if hook_command in s.command_shape]
        if not narrowed:
            # Candidates are canonical entries, not what the caller typed, so
            # a credential in an unrelated hook command must not be listed.
            # ``repr`` is the pre-#2477 command-preview exception documented
            # in ``_classify_leg``: it quotes, and so escapes, each candidate.
            previews = ", ".join(repr(redact_secret_value(s.command_shape)) for s, _ in candidates)
            raise HookNotFoundError(
                f"--hook-command {hook_command!r} matches none of the entries "
                f"under '{event}:{matcher_norm}' (candidates: {previews})."
            )
        candidates = narrowed
    if len(candidates) > 1:
        # Same redaction, and the same pre-#2477 ``repr`` exception, as above.
        previews = ", ".join(repr(redact_secret_value(s.command_shape)) for s, _ in candidates)
        raise AmbiguousHookSelectorError(
            f"{len(candidates)} entries match '{event}:{matcher_norm}'; "
            f"disambiguate with --hook-command <substring> (candidates: {previews})."
        )
    sig, canonical_inner = candidates[0]

    rule_for_canonical = {"matcher": sig.matcher, "hooks": [canonical_inner]}
    rule_for_target = _stamp_rule_for_target(sig.event, rule_for_canonical)

    # Classified from the files the plan captured, so the preview and the
    # host-write question describe the files the apply will write.
    canonical_state, canonical_reason = _classify_dst_file(
        dst_canonical_path,
        sig,
        canonical_inner,
        leg="destination canonical settings",
        read_path=canonical_write_path,
    )
    target_state, target_reason = _classify_dst_file(
        dst_target_path,
        sig,
        canonical_inner,
        leg=f"destination {dst_scope} tier",
        read_path=target_write_path,
    )

    return HookCopyPlan(
        src_project_root=src_root,
        dst_project_root=dst_root,
        dst_scope=dst_scope,
        src_canonical_path=src_canonical_path,
        dst_canonical_path=dst_canonical_path,
        dst_target_path=dst_target_path,
        signature=sig,
        canonical_inner=canonical_inner,
        rule_for_canonical=rule_for_canonical,
        rule_for_target=rule_for_target,
        canonical_state=canonical_state,
        canonical_reason=canonical_reason,
        target_state=target_state,
        target_reason=target_reason,
        dst_canonical_write_path=canonical_write_path,
        dst_target_write_path=target_write_path,
    )


def _classify_dst_file(
    path: Path,
    sig: HookSignature,
    canonical_inner: dict,
    *,
    leg: str,
    read_path: Path | None = None,
) -> tuple[LegState, str]:
    """Lock-free plan-time classification of one destination file.

    A missing file is ``missing`` (the leg creates it); an unreadable or
    non-object file classifies as ``conflict`` so the plan surfaces the
    refusal up front (apply re-derives and refuses the same way).
    *read_path* is the file read (a symlinked leg's captured destination,
    #3023); the reason names the configured *path*.
    """
    read_path = read_path or path
    if not read_path.is_file():
        return ("missing", "")
    doc = _safe_load_json_dict(read_path)
    if doc is None:
        return (
            "conflict",
            f"{leg} ({path}) is not valid JSON (or not a JSON object); fix it manually first.",
        )
    return _classify_leg(doc, sig, canonical_inner, leg=leg)


# ── Apply ───────────────────────────────────────────────────────────


def apply_hook_copy(
    plan: HookCopyPlan,
    *,
    surface: str = "cli_context_settings_copy",
    approved_host_paths: frozenset[Path] = frozenset(),
) -> HookCopyResult:
    """Apply *plan*: Gate A, then canonical leg, then tier leg.

    Both destination sidecar locks are held for the whole transaction in
    sorted order under one shared ``_SETTINGS_LOCK_BUDGET_S`` deadline
    (the settings-migrate pair-lock discipline; the set() dedupes a
    degenerate same-path pair). Both files are re-read and re-classified
    under the locks; the plan-time states are advisory only. Per-leg
    ``st_mtime_ns`` rechecks remain the second layer against direct disk
    edits that bypass the sidecar locks.

    A leg whose configured path is a symlink is read and written at the
    link's destination, so the link survives (#3023), and the destination's
    sidecar is taken beside the configured path's (:func:`settings_lock_paths`).
    With the locks held, both links are read again before anything else: a
    link repointed since the plan, or one that can no longer be written
    through, names a file whose sidecar this copy does not hold, so the copy
    stops with nothing written.

    *approved_host_paths* are the write paths the caller's host-write
    confirmation covered (:attr:`HookCopyPlan.host_write_paths`). The legs
    are classified again under the locks, so a leg that had nothing to write
    at plan time can have something now: every leg that will write outside
    the destination project must be among them, or nothing is written. An
    unconfirmed host write is refused here, not only at the surface.

    Cross-leg conflict rule (module docstring): canonical conflict skips
    both legs; tier conflict still writes the canonical leg. Malformed
    files refuse their leg loudly and are never rewritten — a malformed
    CANONICAL also skips the tier leg (a tier-only write is the
    self-destructing copy this module exists to prevent).

    A caller that dispatched this through ``abandon_sync_on_exit`` (a web
    route offloading it to ``asyncio.to_thread``) can give up while it runs,
    and the lock budget below bounds only the *wait*. The three checks that
    answer that all sit **before the first write**: at entry, once more with
    both locks held, and a last one after both legs have been read and
    validated — that one precedes the canonical *classification* rather than
    the canonical write, because a canonical that classifies ``exact`` makes
    the tier write the first mutation. There is deliberately none between the legs —
    the canonical and tier writes are one transaction, and a tier-only or
    canonical-only outcome is exactly the self-destructing state the cross-leg
    rule exists to prevent, so once the canonical write lands the tier write
    must follow even for an abandoned caller (#2247).
    """
    result = HookCopyResult(
        plan=plan,
        needs_sync=True,
        sync_command=_sync_followup_command(plan.dst_project_root, plan.dst_scope),
    )
    retry_hint = "Re-run the copy to retry."
    abandoned_warning = (
        "the copy was abandoned by its caller (request timeout or "
        "cancellation) before either destination was written; nothing was "
        f"written. {retry_hint}"
    )

    # Checked before Gate A so an abandoned copy stops without scanning the
    # rule or creating a lock sidecar — no filesystem trace at all.
    if sync_is_abandoned():
        result.needs_sync = False
        result.warnings.append(abandoned_warning)
        return result

    gate_a_scan(plan, surface)

    lock_deadline = time.monotonic() + _SETTINGS_LOCK_BUDGET_S

    def _lock_timeout() -> float:
        return max(0.0, lock_deadline - time.monotonic())

    canonical_path = plan.canonical_write_path
    target_path = plan.target_write_path
    lock_paths = settings_lock_paths(
        (plan.dst_canonical_path, canonical_path), (plan.dst_target_path, target_path)
    )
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
                        _lock_unavailable_warning(
                            (plan.dst_canonical_path, plan.dst_target_path), retry_hint
                        )
                    )
                    return result

            # Waiting for these locks is the longest this call can take, so it
            # is where a caller most plausibly gave up. Last chance to stop:
            # everything below is one transaction (#2247). ``return`` releases
            # both locks on the way out.
            if sync_is_abandoned():
                result.needs_sync = False
                result.warnings.append(abandoned_warning)
                return result

            # The links, read again now that their sidecars are held.
            moved = _moved_leg_warning(
                (
                    (plan.dst_canonical_path, canonical_path, "canonical"),
                    (plan.dst_target_path, target_path, plan.dst_scope),
                ),
                retry_hint,
                plan.dst_project_root,
            )
            if moved is not None:
                result.warnings.append(moved)
                return result

            # ── canonical leg ────────────────────────────────────────
            canonical_raw, canonical_mtime_ns = _read_with_mtime(canonical_path)
            if canonical_raw is _MALFORMED:
                result.warnings.append(
                    f"{plan.dst_canonical_path} is not valid JSON (or not a "
                    f"JSON object); refusing to rewrite it — nothing was "
                    f"written (a tier-only copy would be pruned by the next "
                    f"sync). Fix the file manually, then re-run the copy."
                )
                return result
            canonical_doc: dict = canonical_raw if isinstance(canonical_raw, dict) else {}

            # Read both destination legs before the first write so a matcher
            # that drifted to a non-string under either lock rejects the whole
            # copy rather than leaving a canonical-only partial result.
            target_raw, target_mtime_ns = _read_with_mtime(target_path)
            target_doc: dict = target_raw if isinstance(target_raw, dict) else {}
            malformed = _find_nonstring_matchers(
                canonical_doc.get("hooks", {}),
                source="destination canonical settings",
                path=plan.dst_canonical_path,
            )
            if isinstance(target_raw, dict):
                malformed.extend(
                    _find_nonstring_matchers(
                        target_doc.get("hooks", {}),
                        source="destination tier",
                        tier=plan.dst_scope,
                        path=plan.dst_target_path,
                    )
                )
            if malformed:
                result.warnings.append(str(MalformedHookMatcherError(malformed)))
                return result

            # Reading and validating both legs above can take long enough for
            # the caller to give up in between, so re-check rather than trust
            # the post-lock answer. This is the LAST suppression point: it sits
            # after every read and before the first classification, so neither
            # leg has been written yet whichever way they classify. Past it the
            # canonical and tier writes are one transaction (#2247).
            if sync_is_abandoned():
                result.needs_sync = False
                result.warnings.append(abandoned_warning)
                return result

            state, reason = _classify_leg(
                canonical_doc,
                plan.signature,
                plan.canonical_inner,
                leg="destination canonical settings",
            )
            if state == "conflict":
                result.warnings.append(reason)
                return result

            # The host-write gate, judged on what this copy will write now
            # rather than on what the plan expected: a leg the user was not
            # asked about must not be written outside the destination project.
            target_state = (
                None
                if target_raw is _MALFORMED
                else _classify_leg(
                    target_doc,
                    plan.signature,
                    plan.canonical_inner,
                    leg=f"destination {plan.dst_scope} tier",
                )[0]
            )
            unconfirmed = [
                configured
                for writes, configured, write_path in (
                    (state == "missing", plan.dst_canonical_path, canonical_path),
                    (target_state == "missing", plan.dst_target_path, target_path),
                )
                if writes
                and write_path not in approved_host_paths
                and not _is_under_project_root(write_path, plan.dst_project_root)
            ]
            if unconfirmed:
                result.warnings.append(
                    f"{' and '.join(str(p) for p in unconfirmed)} would be written "
                    f"outside the destination project, which was not confirmed; nothing "
                    f"was written. Re-run the copy and confirm the host write."
                )
                return result

            if state == "exact":
                result.canonical_already = True
            else:
                # Compare against the missing-file sentinel ``0`` (the
                # ``_read_with_mtime`` convention), NOT a bare ``is_file()``
                # guard: a concurrent DELETE (mtime → 0) is just as much an
                # external change as an edit, and a bare guard would skip the
                # abort and resurrect the deleted file (settings-migrate
                # precedent, #1382).
                current_canonical_mtime_ns = (
                    canonical_path.stat().st_mtime_ns if canonical_path.is_file() else 0
                )
                if current_canonical_mtime_ns != canonical_mtime_ns:
                    result.warnings.append(
                        f"{plan.dst_canonical_path} was modified by another "
                        f"process during apply; nothing was written. {retry_hint}"
                    )
                    return result
                _write_json(
                    canonical_path,
                    _append_rule(canonical_doc, plan.signature.event, plan.rule_for_canonical),
                )
                result.canonical_written = True

            # ── tier leg ─────────────────────────────────────────────
            if target_raw is _MALFORMED:
                result.warnings.append(
                    f"{plan.dst_target_path} is not valid JSON (or not a JSON "
                    f"object); the canonical entry was written but the "
                    f"{plan.dst_scope} tier was not. Fix the file manually, "
                    f"then re-run the copy or `{result.sync_command}`."
                )
                return result

            state, reason = _classify_leg(
                target_doc,
                plan.signature,
                plan.canonical_inner,
                leg=f"destination {plan.dst_scope} tier",
            )
            if state == "conflict":
                result.warnings.append(reason)
                if result.canonical_written:
                    result.warnings.append(
                        "the canonical entry WAS written — the definition is "
                        "durable; resolve the tier conflict and re-run the "
                        "copy, or let the destination's next settings sync "
                        "surface it through the ownership-merge warnings."
                    )
                return result
            if state == "exact":
                result.target_already = True
                return result
            # 0-sentinel compare for the same delete-race reason as the
            # canonical leg above (#1382).
            current_target_mtime_ns = target_path.stat().st_mtime_ns if target_path.is_file() else 0
            if current_target_mtime_ns != target_mtime_ns:
                result.warnings.append(
                    f"{plan.dst_target_path} was modified by another process "
                    f"during apply; the canonical entry was written but the "
                    f"{plan.dst_scope} tier was not. {retry_hint}"
                )
                return result
            _write_json(
                target_path,
                _append_rule(target_doc, plan.signature.event, plan.rule_for_target),
            )
            result.target_written = True
    except TimeoutError:
        result.warnings.append(
            f"another process held a settings lock past the "
            f"{_SETTINGS_LOCK_BUDGET_S:g}s acquisition budget "
            f"({plan.dst_canonical_path} / {plan.dst_target_path}); nothing "
            f"was written. {retry_hint}"
        )

    return result


# ── Reporting ───────────────────────────────────────────────────────


def format_copy_summary(result: HookCopyResult) -> str:
    """One-line summary for the CLI footer."""
    parts: list[str] = []
    if result.canonical_written:
        parts.append("canonical entry added")
    elif result.canonical_already:
        parts.append("already in canonical")
    if result.target_written:
        parts.append(f"{result.plan.dst_scope} tier rule added")
    elif result.target_already:
        parts.append(f"already at {result.plan.dst_scope} tier")
    if result.warnings:
        parts.append(f"{len(result.warnings)} warning(s)")
    return ", ".join(parts) if parts else "nothing to do"
