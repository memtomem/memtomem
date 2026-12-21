"""Canonical → runtime settings.json integration (Phase D).

Phase D of the "memtomem as canonical context gateway" plan.  A project's
canonical settings live at ``.memtomem/settings.json`` with a ``hooks``
record (keyed by Claude-style event name).  From that single canonical
source we fan out to each installed runtime's hooks file:

* ``~/.claude/settings.json`` — Claude Code (JSON deep-merge into ``hooks``)
* ``~/.codex/hooks.json`` — Codex CLI (same event names + record shape as
  Claude; matchers ``Bash``/``Edit``/``Write`` are accepted natively, so
  the merge is near-identical — the one event Codex lacks,
  ``Notification``, is dropped with a warning)
* ``~/.gemini/settings.json`` — Gemini CLI (event names AND tool-name
  matchers are remapped — ``PreToolUse``→``BeforeTool``, ``Bash``→
  ``run_shell_command`` etc.; unmappable events/matchers are dropped with a
  warning — see :func:`_remap_for_gemini`)

Codex/Gemini have no ``project_local`` hooks target (``target_file`` returns
``None`` there).  Additional runtimes can be added by implementing
:class:`SettingsGenerator` and registering in :data:`SETTINGS_GENERATORS`.

Hooks format (Claude Code ≥ 2.1.104)
-------------------------------------
``hooks`` is a **record** keyed by event name, not an array::

    {
      "hooks": {
        "PostToolUse": [
          {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "..."}]}
        ]
      }
    }

Merge semantics
---------------
* **Additive-only**: memtomem contributions are appended, never overwritten.
* **Identity key**: ``(event, matcher)`` — rules with the same event and
  matcher string are considered the same rule.  On collision the user's
  existing rule wins and a guided warning is emitted.
* **``matcher`` is a string or absent**: validated on the canonical shape by
  :func:`_drop_nonstring_matchers` before any per-runtime translation, so a
  malformed one is dropped with a warning instead of crashing a translator.
* **Formatting**: ``json.dumps(indent=2, sort_keys=False)`` + trailing
  newline.  Byte-for-byte preservation of the user's original formatting is
  explicitly **not** guaranteed — semantic equality is the contract.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import sys
import time
import tomllib
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from memtomem._file_access import stat_if_present
from memtomem.context._abandon import abandon_sync_on_exit, sync_is_abandoned
from memtomem.context._atomic import _file_lock, _lock_path_for, atomic_write_text
from memtomem.storage import sqlite_helpers as _sqlite_helpers
from memtomem.context._host_homes import (
    HostHomes,
    host_home,
    host_kimi_home,
    pinned_host_homes,
)
from memtomem.context.error_redact import redact_secret_value
from memtomem.context.privacy_scan import FileScan, PrivacyBlockedError, scan_text_content

logger = logging.getLogger(__name__)

CANONICAL_SETTINGS_FILE = ".memtomem/settings.json"

# Sentinel for malformed JSON detection (identity-compared via ``is``)
_MALFORMED = object()


class MalformedSettingsError(ValueError):
    """A settings document carries a structurally unusable value (e.g.
    ``hooks`` as a JSON array instead of a record keyed by event name).

    Raised by the merge layer instead of silently coercing — coercion
    destroyed the user's hook configuration and wrote it back with
    ``status="ok"`` (#1229). Engine callers convert it to a per-target
    ``status="error"`` so the file is never rewritten destructively.
    """


@dataclass(frozen=True)
class MalformedHookMatcher:
    """One present-but-non-string hook matcher and its source location."""

    source: str
    path: Path
    event: str
    rule_index: int
    matcher_type: str
    tier: str | None = None


class MalformedHookMatcherError(ValueError):
    """An explicit settings operation encountered malformed hook matchers.

    The message names the offending **file path** for every finding, not
    just the logical leg: copy and migrate raise this to tell the user to
    go hand-edit something, and ``destination tier 'project_local'`` alone
    leaves them guessing which file that is.
    """

    def __init__(self, findings: list[MalformedHookMatcher]) -> None:
        self.findings = tuple(findings)
        details = []
        for finding in self.findings:
            source = (
                f"{finding.source} '{finding.tier}'" if finding.tier is not None else finding.source
            )
            details.append(
                f"{source} ({finding.path}), event '{finding.event}', rule index "
                f"{finding.rule_index}: non-string matcher ({finding.matcher_type})"
            )
        super().__init__(
            "Malformed hook matcher(s) found: "
            + "; ".join(details)
            + ". 'matcher' must be a string. Omit it for match-all, or quote the value."
        )


_KIMI_TOML_TEXT_KEY = "__memtomem_kimi_config_toml__"
_KIMI_BEGIN = "# BEGIN memtomem managed hooks"
_KIMI_END = "# END memtomem managed hooks"

# Whole-call budget for sidecar-lock acquisition across ALL targets (#1145
# review). The web handler offloads ``generate_all_settings`` to a worker
# thread under a 60s ``asyncio.timeout``; an unbounded ``portalocker`` wait
# there would leave an un-cancellable thread parked long after the handler
# already returned 503 (what that thread does when it wakes is bounded
# separately, by ``abandon_sync_on_exit`` — #2218). This budget is shared
# across the per-target locks (claude /
# codex / gemini), NOT per target — a single deadline is computed once and each
# target waits only the remaining time — so the total wait can never approach
# ``N_targets × bound`` and stays comfortably under the handler's 60s no matter
# how many runtimes are registered. On exhaustion a target self-aborts
# (status="aborted"). The CLI path inherits the same budget, strictly better
# than hanging.
_SETTINGS_LOCK_BUDGET_S = 30.0


#: The host-home pin moved to ``context/_host_homes.py`` when the skills
#: engines needed it (#2250): its consumers there are ``scope_resolver`` and
#: ``_runtime_targets``, which must not import this module to learn where
#: ``$HOME`` is. The names stay re-exported — ``pinned_host_homes`` is in
#: ``__all__`` and is the name the dispatch guard looks for, and this module's
#: own targets resolve through ``host_home`` / ``host_kimi_home``.


#: The abort flag moved to ``context/_abandon.py`` when the sibling engines
#: adopted it (#2247) — ``skills`` and ``mcp_servers`` import nothing else from
#: this module, and one 40-line primitive is not worth that dependency. The
#: names stay re-exported here: ``abandon_sync_on_exit`` is in ``__all__`` and
#: is the name the dispatch guard looks for, and ``_sync_is_abandoned`` is what
#: this module's own checks read.
_sync_is_abandoned = sync_is_abandoned


def resolve_scope_path(project_root: Path, scope: str) -> Path:
    """Resolve ``hooks.target_scope`` to the runtime settings file path.

    Single source of truth for the ADR-0010 §3 path math; shared by
    :class:`ClaudeSettingsGenerator`, the Web ``_claude_target`` helper,
    and the detector. Raises ``ValueError`` on unknown scope so a typo in
    config.json surfaces loudly instead of silently writing to the
    fallback path.
    """
    if scope == "user":
        return host_home() / ".claude" / "settings.json"
    if scope == "project_shared":
        return project_root / ".claude" / "settings.json"
    if scope == "project_local":
        return project_root / ".claude" / "settings.local.json"
    raise ValueError(f"Unknown target_scope: {scope!r}")


# ── Protocol + Result ───────────────────────────────────────────────


class SettingsGenerator(Protocol):
    """Protocol for runtime-specific settings generators."""

    name: str

    def is_available(self, project_root: Path) -> bool:
        """``True`` if the runtime is installed for this project.

        Per ADR-0010 §3 the probe is "any of the resolved scopes is a
        plausible target dir": ``~/.claude/`` for user-tier, or
        ``<project_root>/.claude/`` for project-tier. Used to skip
        generators whose runtime isn't installed.  Generators must
        **not** auto-create the runtime's home directory.
        """
        ...

    def target_file(self, project_root: Path, scope: str) -> Path | None:
        """Return the runtime's settings file for *scope*.

        ``None`` means "no runtime fan-out for this (runtime, scope)" —
        e.g. Codex/Gemini have no ``project_local`` hooks target. Every
        consumer treats ``None`` as *skipped* (no write, not an error).
        """
        ...

    def canonical_source(self, project_root: Path) -> Path:
        """Return the path to ``.memtomem/settings.json``."""
        ...

    def merge(
        self,
        existing: dict | None,
        contributions: dict,
    ) -> tuple[dict, list[str]]:
        """Deep-merge *contributions* into *existing*.

        Returns ``(merged_dict, warning_messages)``.  Each warning must
        contain: (a) the conflicting hook name, (b) the reason for
        skipping, (c) a concrete remediation step.
        """
        ...


@dataclass
class SettingsSyncResult:
    """Result of a settings generate/sync/diff operation."""

    status: str  # "ok", "skipped", "error", "aborted", "in sync", etc.
    reason: str = ""
    warnings: list[str] = field(default_factory=list)
    target: Path | None = None
    #: Machine-readable cause for a refusal row, so a surface can localize it
    #: without parsing ``reason``. Only ``"privacy_blocked"`` is set today.
    reason_code: str | None = None


# ── Generators ──────────────────────────────────────────────────────

SETTINGS_GENERATORS: dict[str, SettingsGenerator] = {}


def _register(gen: SettingsGenerator) -> SettingsGenerator:
    SETTINGS_GENERATORS[gen.name] = gen
    return gen


# ── Hook-rule ownership marker (ADR-0019) ───────────────────────────
#
# memtomem stamps every hook rule it generates with an ownership marker so a
# later ``mm context sync`` can recognize — and *update* — its own previously
# emitted rules instead of treating them as user conflicts (issue #1110). The
# marker uses only **officially documented** handler fields (a custom key risks
# strict-schema rejection of the whole settings file):
#   * Gemini handlers carry ``name`` → prefix ``memtomem-`` (synthesized in
#     :func:`_ensure_gemini_handler_names`).
#   * Claude/Codex command handlers carry ``statusMessage`` → reserved prefix
#     ``"memtomem · "`` (stamped by :func:`_stamp_status_markers`).
# Both prefixes are a *reserved namespace*: a rule whose handler name/
# statusMessage starts with them is memtomem-owned and will be overwritten on
# re-sync. Hand-editing such a rule while keeping the prefix loses the edit.
_MEMTOMEM_NAME_PREFIX = "memtomem-"
_MEMTOMEM_STATUS_PREFIX = "memtomem · "


def _handler_is_memtomem_owned(handler: object) -> bool:
    """True if *handler* carries a memtomem ownership marker (name/statusMessage)."""
    if not isinstance(handler, dict):
        return False
    name = handler.get("name")
    if isinstance(name, str) and name.startswith(_MEMTOMEM_NAME_PREFIX):
        return True
    status = handler.get("statusMessage")
    return isinstance(status, str) and status.startswith(_MEMTOMEM_STATUS_PREFIX)


def _rule_is_memtomem_owned(rule: object) -> bool:
    """True if any handler in *rule* is memtomem-owned."""
    if not isinstance(rule, dict):
        return False
    handlers = rule.get("hooks")
    if not isinstance(handlers, list):
        return False
    return any(_handler_is_memtomem_owned(h) for h in handlers)


def _rule_commands(rule: object) -> set[str]:
    """Set of handler ``command`` strings in *rule* (for the legacy-rule heuristic)."""
    if not isinstance(rule, dict):
        return set()
    handlers = rule.get("hooks")
    if not isinstance(handlers, list):
        return set()
    return {
        h["command"] for h in handlers if isinstance(h, dict) and isinstance(h.get("command"), str)
    }


def _strip_ownership_markers(rule: dict) -> dict:
    """Return a copy of *rule* with the marker-carrier fields removed.

    Used for *functional* comparison. The marker lives in cosmetic handler
    fields — ``name`` (Gemini's ``/hooks disable`` handle) and ``statusMessage``
    (Claude/Codex spinner text) — which do not change what the hook *does*
    (``type``/``command``/``timeout``/``matcher``). Both are dropped **entirely
    and symmetrically** so comparison turns purely on hook function. Stripping
    only the memtomem prefix would be asymmetric: a target with no
    ``statusMessage`` would compare equal to a stamped contribution while a
    user's raw pre-stamp ``statusMessage`` would not — hiding/raising conflicts
    inconsistently (Codex review). A genuine cosmetic-only change to a
    memtomem-owned rule still propagates: such a rule is replaced wholesale by
    the merge's in-place owned-slot pass, not gated on this comparison.
    """
    handlers = rule.get("hooks")
    if not isinstance(handlers, list):
        return rule
    new_handlers: list = []
    for h in handlers:
        if not isinstance(h, dict):
            new_handlers.append(h)
            continue
        nh = {k: v for k, v in h.items() if k not in ("name", "statusMessage")}
        new_handlers.append(nh)
    return {**rule, "hooks": new_handlers}


def _rule_content_equal(a: object, b: object) -> bool:
    """True if *a* and *b* are functionally equal (ignoring marker-carrier fields).

    Shared outside this module by the Web hooks diff and settings-migrate
    planner; keep its cosmetic-field semantics aligned with merge behavior.
    """
    if not isinstance(a, dict) or not isinstance(b, dict):
        return a == b
    return _strip_ownership_markers(a) == _strip_ownership_markers(b)


def _stamp_status_markers(contributions: dict) -> dict:
    """Return a deep copy of *contributions* with the ownership marker stamped.

    Sets ``statusMessage`` on every **command** handler to a reserved-prefixed
    string. Author text is preserved after the prefix (so a canonical
    ``statusMessage`` still shows a meaningful spinner message) and an
    already-prefixed value is left unchanged — making the stamp a pure,
    deterministic function of the handler so re-sync stays idempotent. Used by
    the Claude/Codex generators; Gemini marks via ``name`` instead and must not
    receive ``statusMessage`` (not a Gemini handler field).
    """
    src_hooks = contributions.get("hooks", {})
    if not isinstance(src_hooks, dict):
        return contributions
    out_hooks: dict[str, list] = {}
    for event, rules in src_hooks.items():
        if not isinstance(rules, list):
            out_hooks[event] = rules
            continue
        new_rules: list = []
        for rule in rules:
            if not isinstance(rule, dict):
                new_rules.append(rule)
                continue
            new_rule = dict(rule)
            handlers = rule.get("hooks")
            if isinstance(handlers, list):
                new_handlers: list = []
                for handler in handlers:
                    if not isinstance(handler, dict) or handler.get("type") != "command":
                        new_handlers.append(handler)
                        continue
                    new_handler = dict(handler)
                    existing = new_handler.get("statusMessage")
                    if isinstance(existing, str):
                        if not existing.startswith(_MEMTOMEM_STATUS_PREFIX):
                            new_handler["statusMessage"] = f"{_MEMTOMEM_STATUS_PREFIX}{existing}"
                    else:
                        new_handler["statusMessage"] = f"{_MEMTOMEM_STATUS_PREFIX}{event}"
                    new_handlers.append(new_handler)
                new_rule["hooks"] = new_handlers
            new_rules.append(new_rule)
        out_hooks[event] = new_rules
    return {**contributions, "hooks": out_hooks}


def _normalize_matcher(value: object) -> str | None:
    """Return a normalized matcher string, or ``None`` when malformed.

    Callers pass ``rule.get("matcher", "")`` so an absent matcher remains the
    valid match-all value ``""``. A present non-string can never collapse into
    that identity.
    """
    if not isinstance(value, str):
        return None
    return value.strip()


def _find_nonstring_matchers(
    hooks_record: object,
    *,
    source: str,
    path: Path,
    tier: str | None = None,
) -> list[MalformedHookMatcher]:
    """Return located findings for every dict rule with a non-string matcher."""
    if not isinstance(hooks_record, dict):
        return []
    findings: list[MalformedHookMatcher] = []
    for event, rules in hooks_record.items():
        if not isinstance(event, str) or not isinstance(rules, list):
            continue
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                continue
            matcher = rule.get("matcher", "")
            if _normalize_matcher(matcher) is not None:
                continue
            findings.append(
                MalformedHookMatcher(
                    source=source,
                    tier=tier,
                    path=path,
                    event=event,
                    rule_index=index,
                    matcher_type=type(matcher).__name__,
                )
            )
    return findings


def _redact_tokens(tokens: list[str]) -> str:
    """Comma-joined matcher tokens for a warning, each one redacted.

    The sibling of :func:`_hook_label` for the drop-with-warning legs. Those
    warnings name the label AND repeat the offending tokens the matcher was
    split into, so redacting only the label left the credential in plain sight
    one clause later (#2477/#2478 round-2 review).
    """
    return ", ".join(redact_secret_value(token) for token in tokens)


def _hook_label(event: str, matcher: object) -> str:
    """``event:matcher`` label for an engine warning, both halves redacted.

    Event and matcher are read verbatim out of the caller's settings file, so
    either can be secret-shaped. The event half has been redacted since #2030;
    the matcher half was not, which leaked a credential-shaped matcher through
    every consumer of these warnings — the CLI sync surface, the MCP wire, and
    the ``/api/settings/sync`` JSON the dashboard renders. Redacting at the one
    place the label is built keeps all three in agreement instead of asking
    each display boundary to remember (#2477/#2478 sweep).

    Redaction only. Control characters are escaped at the display boundary
    (:func:`~memtomem._runtime_paths.scrub_text`), because the structured
    consumers of these warnings must keep the raw bytes.
    """
    shown_event = redact_secret_value(event)
    if not matcher:
        return shown_event
    return f"{shown_event}:{redact_secret_value(str(matcher))}"


def _drop_nonstring_matchers(contributions: dict) -> tuple[dict, list[str]]:
    """Drop canonical hook rules whose ``matcher`` is present but not a string.

    The canonical record is user-authored JSON, and ``"matcher": ["Bash"]`` is
    a plausible typo — several neighbouring config fields *are* arrays. Every
    runtime translator downstream assumes a string, each failing differently:
    Gemini feeds it to ``re.sub`` (``TypeError: expected string or bytes-like
    object``), the shared additive merge keys rules by it (``TypeError:
    unhashable type``), and Kimi ``str()``-coerces it into a matcher that can
    never fire. Validating **once, on the canonical shape** — before any
    per-runtime translation — turns all three into the drop-with-warning
    ADR-0018 §5 promises (issue #1983).

    An **absent** ``matcher`` is valid and means match-all; only a matcher that
    is present and non-string is malformed. Non-dict rules pass through
    untouched — every translator already skips them.

    The warning names the offending event, which is a user-authored dict key
    and can therefore be secret-shaped; these warnings reach the MCP wire via
    the settings generate / diff / sync branches, so the event is scrubbed the
    same way :func:`~memtomem.context.settings_doctor.format_malformed_warning`
    scrubs its own (#2030).
    """
    src_hooks = contributions.get("hooks")
    if not isinstance(src_hooks, dict):
        return contributions, []
    warnings: list[str] = []
    out: dict = {}
    for event, rules in src_hooks.items():
        if not isinstance(rules, list):
            out[event] = rules
            continue
        kept: list = []
        for rule in rules:
            if isinstance(rule, dict) and _normalize_matcher(rule.get("matcher", "")) is None:
                shown_event = redact_secret_value(event)
                warnings.append(
                    f"Hook rule under '{shown_event}' has a non-string matcher "
                    f"({type(rule.get('matcher')).__name__}) and was dropped: "
                    f"'matcher' must be a string. Omit it to match every "
                    f"{shown_event}, or quote the value."
                )
                continue
            kept.append(rule)
        out[event] = kept
    if not warnings:
        # Nothing dropped → hand back the caller's object, so a clean canonical
        # keeps travelling by identity (no copy per generator).
        return contributions, []
    return {**contributions, "hooks": out}, warnings


def _merge_hooks_record(
    existing: dict | None,
    contributions: dict,
) -> tuple[dict, list[str]]:
    """Additive merge of record-format ``hooks``, ownership-aware (ADR-0019).

    Identity key is ``(event, matcher)``. On a same-key collision:

    * an existing **memtomem-owned** rule (carries the ownership marker) is
      *replaced* by the freshly generated contribution — memtomem updates its
      own rules across releases (issue #1110) — while any *user* rules under
      the same matcher are preserved;
    * an existing **user** rule wins and a guided warning is emitted (the
      long-standing "user rules always win" contract). When the user rule
      shares a command with the contribution it is most likely a memtomem rule
      from before ownership markers existed, so the warning is sharpened to
      guide the one-time cleanup — but the rule is **never** silently
      overwritten.

    Shared by Claude and Codex (identical event names + record shape); Gemini
    remaps event/matcher names via :func:`_remap_for_gemini` first, then merges
    the remapped record through here, so semantics stay identical across
    runtimes. Contributions are expected to be marker-stamped before this call
    (Claude/Codex via :func:`_stamp_status_markers`, Gemini via
    :func:`_ensure_gemini_handler_names`).
    """
    warnings: list[str] = []
    if existing is not None and not isinstance(existing, dict):
        raise MalformedSettingsError(
            f"settings root must be a JSON object, found {type(existing).__name__}"
        )
    merged = dict(existing) if existing else {}

    contrib_hooks: dict = contributions.get("hooks", {})
    if not isinstance(contrib_hooks, dict):
        contrib_hooks = {}
    raw_hooks = merged.get("hooks", {})
    if raw_hooks is None:
        raw_hooks = {}
    if not isinstance(raw_hooks, dict):
        # Type-check BEFORE coercing: ``dict()`` over a list of rule dicts
        # silently turns e.g. [{"matcher": ..., "hooks": [...]}] into the
        # garbage {"matcher": "hooks"}, which then overwrites the user's
        # entire hook configuration with status="ok" (#1229). Refuse loudly
        # — the engine degrades this to a per-target error status.
        raise MalformedSettingsError(
            f"'hooks' must be a record keyed by event name, found {type(raw_hooks).__name__}"
        )
    existing_hooks: dict = dict(raw_hooks)

    for event, rules in contrib_hooks.items():
        if not isinstance(rules, list):
            continue
        if event not in existing_hooks:
            # An empty contribution list only matters for events already in
            # the target (Pass 1 prunes stale owned rules there); copying it
            # into a target that never had the event is pure noise.
            if rules:
                existing_hooks[event] = list(rules)
            continue

        # Same loud-refusal contract one level down: ``list()`` over a dict
        # event value yields its key strings (written back as "rules"), and
        # over a scalar raises TypeError past the MalformedSettingsError
        # catch (Codex review on #1229).
        raw_rules = existing_hooks[event]
        if not isinstance(raw_rules, list):
            raise MalformedSettingsError(
                f"'hooks.{event}' must be a list of rules, found {type(raw_rules).__name__}"
            )
        existing_rules: list = list(raw_rules)
        contrib_rules: list[dict] = [r for r in rules if isinstance(r, dict)]
        # Contributions queued per matcher (FIFO, order preserved) so each
        # memtomem-owned slot consumes exactly one — never double-replacing or
        # dropping a contribution when canonical emits two rules per matcher.
        contrib_by_matcher: dict[str, list[dict]] = {}
        for c in contrib_rules:
            contrib_by_matcher.setdefault(c.get("matcher", ""), []).append(c)

        # Pass 1 — walk existing rules in place: a memtomem-owned rule is
        # replaced by the next unconsumed contribution of the same matcher
        # (memtomem updates its own rule across releases, issue #1110); an
        # owned rule memtomem no longer emits is dropped; user rules are kept
        # verbatim and in position.
        result_rules: list = []
        consumed: dict[str, int] = {}
        placed_ids: set[int] = set()
        replaced_any = False
        for r in existing_rules:
            if isinstance(r, dict) and _rule_is_memtomem_owned(r):
                matcher = r.get("matcher", "")
                if not isinstance(matcher, str):
                    # This lookup would key a dict by an unhashable value. The
                    # ownership marker is authoritative (ADR-0019): releases
                    # before the canonical-shape validator stamped and wrote a
                    # malformed matcher to Claude/Codex targets before Gemini
                    # aborted the sync (#1983), so such a rule IS plausibly
                    # memtomem's own broken output — keeping it verbatim would
                    # strand it beside its corrected replacement forever. Prune
                    # it with a warning; a hand-edit that kept the marker loses
                    # the edit by the marker's documented contract.
                    warnings.append(
                        f"Removed a memtomem-managed hook rule under "
                        f"'{redact_secret_value(event)}' "
                        f"with a non-string matcher "
                        f"({type(matcher).__name__}): 'matcher' must be a "
                        f"string. A previous memtomem version may have "
                        f"written it before matcher validation existed."
                    )
                    continue
                queue = contrib_by_matcher.get(matcher, [])
                idx = consumed.get(matcher, 0)
                if idx < len(queue):
                    c = queue[idx]
                    consumed[matcher] = idx + 1
                    placed_ids.add(id(c))
                    result_rules.append(c)
                    replaced_any = True
                # else: no current contribution for this matcher → drop the
                # stale memtomem rule.
                continue
            result_rules.append(r)

        # Pass 2 — contributions not consumed by an owned slot merge additively
        # against the *user* rules. Claude Code allows the same matcher to
        # appear more than once, so user rules stay as a list (not collapsed).
        for c in contrib_rules:
            if id(c) in placed_ids:
                continue
            matcher = c.get("matcher", "")
            same_user = [
                r
                for r in result_rules
                if isinstance(r, dict)
                and r.get("matcher", "") == matcher
                and not _rule_is_memtomem_owned(r)
            ]
            if not same_user:
                result_rules.append(c)
                continue
            if any(_rule_content_equal(u, c) for u in same_user):
                # Already present ignoring our marker — leave the user's copy
                # untouched rather than rewrite it just to add the marker.
                continue
            label = _hook_label(event, matcher)
            contrib_commands = _rule_commands(c)
            if contrib_commands and any(contrib_commands & _rule_commands(u) for u in same_user):
                warnings.append(
                    f"Hook rule '{label}' has the same command as a "
                    f"memtomem-managed rule but no ownership marker. If this "
                    f"is a memtomem-managed rule from a previous version, "
                    f"remove it, then re-run "
                    f"`mm context sync --include=settings` to let memtomem "
                    f"update it."
                )
            else:
                warnings.append(
                    f"Skipped memtomem hook '{label}': the target settings "
                    f"already contain a user-owned rule with the same "
                    f"event+matcher. Change one matcher to keep both rules, "
                    f"or remove the user rule and re-run "
                    f"`mm context sync --include=settings` to replace it."
                )

        if replaced_any:
            logger.debug("Updated memtomem-managed hook rule(s) for event %r", event)
        existing_hooks[event] = result_rules

    # Prune memtomem-owned rules from events the canonical no longer emits at
    # all. The ownership marker makes them safe to remove; user rules under the
    # same event are preserved, and an event left empty is dropped entirely.
    #
    # A bare ownership check on purpose — the same rule Pass 1 applies: an
    # owned rule with a malformed matcher is pruned here too (with the same
    # warning), so it cannot survive or vanish purely on whether the canonical
    # still names its event (#1983 review).
    for event in list(existing_hooks):
        if event in contrib_hooks:
            continue
        rules = existing_hooks[event]
        if not isinstance(rules, list):
            continue
        kept: list = []
        for r in rules:
            if not (isinstance(r, dict) and _rule_is_memtomem_owned(r)):
                kept.append(r)
                continue
            if not isinstance(r.get("matcher", ""), str):
                warnings.append(
                    f"Removed a memtomem-managed hook rule under "
                    f"'{redact_secret_value(event)}' "
                    f"with a non-string matcher "
                    f"({type(r.get('matcher')).__name__}): 'matcher' must be "
                    f"a string. A previous memtomem version may have written "
                    f"it before matcher validation existed."
                )
        if len(kept) == len(rules):
            continue
        if kept:
            existing_hooks[event] = kept
        else:
            del existing_hooks[event]

    # Write the worked copy back only when the target already had the key
    # (Pass 1/2 replacements and the stale-owned prune must land) or the merge
    # produced content — injecting a cosmetic ``"hooks": {}`` into a target
    # that never had one made diff report a false "out of sync" and sync
    # rewrite the user's file just to add the empty key (#1229).
    if "hooks" in merged or existing_hooks:
        merged["hooks"] = existing_hooks
    return merged, warnings


@dataclass
class ClaudeSettingsGenerator:
    """Fan out canonical hooks to ``~/.claude/settings.json``."""

    name: str = "claude_settings"

    def is_available(self, project_root: Path) -> bool:
        # Loosened per ADR-0010 §3: tile shows up if Claude Code has any
        # settings home for this project — user-tier or project-tier.
        return (host_home() / ".claude").is_dir() or (project_root / ".claude").is_dir()

    def target_file(self, project_root: Path, scope: str) -> Path:
        return resolve_scope_path(project_root, scope)

    def canonical_source(self, project_root: Path) -> Path:
        return project_root / CANONICAL_SETTINGS_FILE

    def merge(
        self,
        existing: dict | None,
        contributions: dict,
    ) -> tuple[dict, list[str]]:
        """Ownership-aware merge of record-format ``hooks`` (ADR-0019)."""
        clean, matcher_warnings = _drop_nonstring_matchers(contributions)
        merged, merge_warnings = _merge_hooks_record(existing, _stamp_status_markers(clean))
        return merged, matcher_warnings + merge_warnings


_register(ClaudeSettingsGenerator())


# ── Codex + Gemini hook fan-out (ADR-0010 multi-runtime) ─────────────
#
# Canonical hook event names are Claude's. Mappings below were verified
# against official docs this session: code.claude.com/docs/en/hooks,
# learn.chatgpt.com/docs/hooks, and gemini-cli
# docs/hooks/writing-hooks.md (event list + tool-name matchers).

# Events Codex understands. Codex shares Claude's event names and accepts
# Bash/Edit/Write matchers natively, so supported events pass through
# unchanged; canonical events outside this set (Notification) are dropped
# with a warning.
#
# ``SessionEnd`` is here because Codex documents it ("When the main thread
# ends SessionEnd" — learn.chatgpt.com/docs/hooks). It was previously
# grouped with ``Notification`` as unsupported, which silently withheld
# every canonical SessionEnd hook from Codex (#1976).
_CODEX_EVENTS: frozenset[str] = frozenset(
    {
        "SessionStart",
        "SessionEnd",
        "SubagentStart",
        "PreToolUse",
        "PermissionRequest",
        "PostToolUse",
        "PreCompact",
        "PostCompact",
        "UserPromptSubmit",
        "SubagentStop",
        "Stop",
    }
)

# Canonical (Claude) event → Gemini event. Canonical events with no entry
# here have no Gemini equivalent and are dropped with a warning.
#
# ``UserPromptSubmit`` and ``Stop`` are **best-effort lifecycle mappings — not
# a verified 1:1**. Gemini's docs define no exact analog for either; we map
# them so memtomem's prompt-time context-injection (UserPromptSubmit) and
# session-close (Stop) hook paths still fire on Gemini — ``BeforeAgent``
# injects context before agent processing, ``AfterAgent`` runs after the agent
# completes — while acknowledging the firing timing is approximate, not
# formally identical (see ADR-0018).
_GEMINI_EVENT_MAP: dict[str, str] = {
    "PreToolUse": "BeforeTool",
    "PostToolUse": "AfterTool",
    "SessionStart": "SessionStart",
    "SessionEnd": "SessionEnd",
    "Notification": "Notification",
    "PreCompact": "PreCompress",
    "UserPromptSubmit": "BeforeAgent",  # best-effort — approximate timing
    "Stop": "AfterAgent",  # best-effort — approximate timing
}

# Gemini events whose matcher is a *tool name* (matcher must be remapped);
# other Gemini events take their matcher through unchanged.
_GEMINI_TOOL_EVENTS: frozenset[str] = frozenset({"BeforeTool", "AfterTool", "BeforeToolSelection"})

# Claude tool token → Gemini built-in tool name. Claude matchers are
# tool-name regexes (e.g. "Edit|Write"); each pipe-delimited token is
# mapped. A token with no entry here makes the hook undeliverable (it could
# never fire), so the rule is dropped with a warning rather than emitted.
_GEMINI_TOOL_MAP: dict[str, str] = {
    "Bash": "run_shell_command",
    # Gemini's in-place edit tool is ``replace``; ``write_file`` is whole-file
    # create/overwrite. Claude Edit/MultiEdit are surgical edits → ``replace``;
    # Claude Write (full file) → ``write_file``. Verified against gemini-cli
    # docs/tools/file-system.md.
    "Edit": "replace",
    "MultiEdit": "replace",
    "Write": "write_file",
    "Read": "read_file",
}


def _codex_target_file(project_root: Path, scope: str) -> Path | None:
    """Codex hooks file per scope. ``project_local`` has no fan-out (``None``)."""
    if scope == "user":
        return host_home() / ".codex" / "hooks.json"
    if scope == "project_shared":
        return project_root / ".codex" / "hooks.json"
    if scope == "project_local":
        return None
    raise ValueError(f"Unknown target_scope: {scope!r}")


def _gemini_target_file(project_root: Path, scope: str) -> Path | None:
    """Gemini settings file per scope. ``project_local`` has no fan-out (``None``)."""
    if scope == "user":
        return host_home() / ".gemini" / "settings.json"
    if scope == "project_shared":
        return project_root / ".gemini" / "settings.json"
    if scope == "project_local":
        return None
    raise ValueError(f"Unknown target_scope: {scope!r}")


def _kimi_target_file(project_root: Path, scope: str) -> Path | None:
    """Kimi config file per scope. ``project_local`` has no fan-out."""
    if scope == "user":
        return host_kimi_home() / "config.toml"
    if scope == "project_shared":
        return project_root / ".kimi" / "config.toml"
    if scope == "project_local":
        return None
    raise ValueError(f"Unknown target_scope: {scope!r}")


# ``SessionEnd`` is the one event whose *contract* differs between Claude and
# Codex, so passing it through verbatim (as every other supported event is)
# would emit configuration Codex rejects or silently never fires:
#
# * **timeout.** Codex gives SessionEnd 1s by default and caps it at 3s, while
#   every other Codex event defaults to 600s. Claude lets a per-hook timeout
#   raise its 1.5s shared budget up to 60s, so a perfectly legal canonical
#   ``timeout: 30`` is out of contract on Codex.
# * **matcher.** Claude filters SessionEnd on ``reason`` — one of ``clear``,
#   ``resume``, ``logout``, ``prompt_input_exit``,
#   ``bypass_permissions_disabled``, ``other``. Codex documents ``reason`` as
#   *always* ``other``, so a rule carrying one of the five Claude-only
#   literals is dead on arrival there rather than merely narrow.
_CODEX_SESSION_END_MAX_TIMEOUT = 3

# Codex's ``matcher`` is a **regex string**, not an enum ("The matcher field
# is a regex string that filters when hooks fire"), so this is a deny-list of
# the exact Claude ``reason`` literals that cannot match ``other`` — not an
# allow-list of the matchers we happen to recognise. An allow-list would drop
# ``^other$``, ``.*``, ``*`` and ``other|clear``, every one of which does fire
# on Codex, and it would keep doing so for any reason Codex adds later.
# Emulating a regex engine to decide the general case is not worth it: when in
# doubt the rule passes through, because a hook that fires more often than
# intended is recoverable and one silently deleted in translation is not.
_CODEX_SESSION_END_DEAD_MATCHERS = frozenset(
    {"clear", "resume", "logout", "prompt_input_exit", "bypass_permissions_disabled"}
)


def _clamp_codex_session_end(rules: list) -> tuple[list, list[str]]:
    """Bring canonical ``SessionEnd`` rules inside Codex's contract.

    Over-long timeouts are clamped rather than dropped — a shorter hook still
    runs. A matcher is dropped only when it is a Claude ``reason`` literal
    Codex can never produce, or when it is not a string at all: Codex's
    matcher field is a regex *string*, and a non-string reaches the merge as
    an unhashable dict key.

    Through :meth:`CodexSettingsGenerator.merge` the non-string case is
    already gone — :func:`_drop_nonstring_matchers` rejects it on the
    canonical shape, for every runtime (#1983). The check stays because this
    helper is also called directly and its very next line, a ``frozenset``
    membership test, is itself unhashable-unsafe.
    """
    warnings: list[str] = []
    kept: list = []
    for rule in rules:
        if not isinstance(rule, dict):
            kept.append(rule)
            continue
        # An absent matcher is valid and means "every SessionEnd" — only a
        # matcher that is *present* and non-string is malformed.
        matcher = rule.get("matcher", "")
        if not isinstance(matcher, str):
            warnings.append(
                f"SessionEnd hook with a non-string matcher ({type(matcher).__name__}) "
                "was dropped from the Codex hooks file: Codex's matcher is a regex "
                "string. Omit the matcher to run on every Codex SessionEnd."
            )
            continue
        if matcher in _CODEX_SESSION_END_DEAD_MATCHERS:
            warnings.append(
                f"SessionEnd hook with matcher {matcher!r} was dropped from the Codex "
                "hooks file: that is a Claude-only 'reason', and Codex documents "
                "SessionEnd's reason as always 'other', so this rule could never fire "
                "there. Omit the matcher or use 'other' to run on every Codex "
                "SessionEnd."
            )
            continue
        handlers = rule.get("hooks")
        if not isinstance(handlers, list):
            kept.append(rule)
            continue
        new_handlers = []
        for handler in handlers:
            if not isinstance(handler, dict):
                new_handlers.append(handler)
                continue
            timeout = handler.get("timeout")
            if (
                isinstance(timeout, (int, float))
                and not isinstance(timeout, bool)
                and timeout > _CODEX_SESSION_END_MAX_TIMEOUT
            ):
                handler = {**handler, "timeout": _CODEX_SESSION_END_MAX_TIMEOUT}
                warnings.append(
                    f"SessionEnd hook timeout {timeout}s exceeds the "
                    f"{_CODEX_SESSION_END_MAX_TIMEOUT}s Codex allows for that event "
                    f"and was clamped in the Codex hooks file. Other runtimes keep "
                    f"the canonical value."
                )
            new_handlers.append(handler)
        kept.append({**rule, "hooks": new_handlers})
    return kept, warnings


def _filter_codex_events(contributions: dict) -> tuple[dict, list[str]]:
    """Drop canonical events Codex doesn't support (Notification).

    Codex shares Claude's event names and accepts Bash/Edit/Write matchers,
    so supported events pass through verbatim; only the unsupported ones are
    dropped, each with a warning. ``SessionEnd`` is the one exception — see
    :func:`_clamp_codex_session_end` for the contract it has to satisfy.
    """
    warnings: list[str] = []
    src_hooks = contributions.get("hooks", {})
    if not isinstance(src_hooks, dict):
        return {"hooks": {}}, warnings
    out: dict[str, list] = {}
    for event, rules in src_hooks.items():
        if event not in _CODEX_EVENTS:
            warnings.append(
                f"Hook event '{redact_secret_value(event)}' has no Codex "
                f"equivalent and was dropped "
                f"from the Codex hooks file. Codex supports: "
                f"{', '.join(sorted(_CODEX_EVENTS))}."
            )
            continue
        if event == "SessionEnd" and isinstance(rules, list):
            rules, session_end_warnings = _clamp_codex_session_end(rules)
            warnings.extend(session_end_warnings)
            if not rules:
                continue
        out[event] = rules
    return {"hooks": out}, warnings


_KIMI_EVENT_MAP: dict[str, str] = {
    "SessionStart": "SessionStart",
    "PreToolUse": "PreToolUse",
    "PostToolUse": "PostToolUse",
    "UserPromptSubmit": "UserPromptSubmit",
    "Stop": "Stop",
}

_KIMI_TOOL_EVENTS: frozenset[str] = frozenset({"PreToolUse", "PostToolUse"})

_KIMI_TOOL_MAP: dict[str, str] = {
    "Bash": "Shell",
    "Read": "ReadFile",
    "Write": "WriteFile",
    "Edit": "StrReplaceFile",
    "MultiEdit": "StrReplaceFile",
}


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _map_kimi_matcher(matcher: str) -> tuple[str | None, list[str]]:
    matcher = matcher.strip()
    if not matcher:
        return "*", []
    mapped: list[str] = []
    unmapped: list[str] = []
    for raw in matcher.split("|"):
        token = raw.strip()
        if not token:
            continue
        kimi_tool = _KIMI_TOOL_MAP.get(token)
        if kimi_tool is None:
            unmapped.append(token)
        elif kimi_tool not in mapped:
            mapped.append(kimi_tool)
    if unmapped:
        return None, unmapped
    return "|".join(mapped) if mapped else "*", []


def _render_kimi_hooks(contributions: dict) -> tuple[str, list[str]]:
    warnings: list[str] = []
    src_hooks = contributions.get("hooks", {})
    if not isinstance(src_hooks, dict):
        return "", warnings
    chunks: list[str] = []
    for event, rules in src_hooks.items():
        kimi_event = _KIMI_EVENT_MAP.get(event)
        if kimi_event is None:
            warnings.append(
                f"Hook event '{redact_secret_value(event)}' has no Kimi equivalent and was dropped."
            )
            continue
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            matcher = str(rule.get("matcher", ""))
            if kimi_event in _KIMI_TOOL_EVENTS:
                mapped_matcher, unmapped = _map_kimi_matcher(matcher)
                if mapped_matcher is None:
                    warnings.append(
                        f"Hook '{_hook_label(event, matcher)}' matcher "
                        f"token(s) {_redact_tokens(unmapped)} have no Kimi tool "
                        f"equivalent; rule dropped."
                    )
                    continue
                matcher = mapped_matcher
            handlers = rule.get("hooks", [])
            if not isinstance(handlers, list):
                continue
            for handler in handlers:
                if not isinstance(handler, dict) or handler.get("type") != "command":
                    continue
                command = handler.get("command")
                if not isinstance(command, str) or not command.strip():
                    continue
                rows = [
                    "[[hooks]]",
                    f"event = {_toml_string(kimi_event)}",
                    f"matcher = {_toml_string(matcher)}",
                    f"command = {_toml_string(command)}",
                ]
                timeout = handler.get("timeout")
                if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
                    rows.append(f"timeout = {timeout}")
                chunks.append("\n".join(rows))
    return "\n\n".join(chunks), warnings


def _replace_kimi_managed_block(existing: str, body: str) -> str:
    block_body = body.strip()
    block = f"{_KIMI_BEGIN}\n{block_body}\n{_KIMI_END}\n" if block_body else ""
    pattern = re.compile(
        r"(?ms)^# BEGIN memtomem managed hooks\n.*?^# END memtomem managed hooks\n?"
    )
    if pattern.search(existing):
        # Callable replacement — a plain-string replacement is processed as a
        # template, so the ``\\`` sequences ``_toml_string`` emits for
        # backslash-bearing hook commands (regex ``\b``, Windows paths) get
        # halved and literal ``\n`` becomes a raw newline, corrupting the
        # TOML on the second and every later sync (the first sync takes the
        # concat branch below and was unaffected).
        updated = pattern.sub(lambda _m: block, existing)
    else:
        updated = existing.rstrip()
        if updated and block:
            updated += "\n\n"
        updated += block
    return updated.rstrip() + ("\n" if updated.rstrip() else "")


def _map_gemini_matcher(matcher: str) -> tuple[str | None, list[str]]:
    """Map a Claude tool-name matcher to Gemini tool names.

    Returns ``(mapped_matcher, unmapped_tokens)``. An empty matcher (Claude
    "all tools") maps to ``"*"``. Pipe-delimited tokens are mapped
    individually and de-duplicated. If *any* token has no Gemini equivalent
    the rule is undeliverable, so ``unmapped_tokens`` is returned non-empty
    and ``mapped_matcher`` is ``None`` (the caller drops the rule).
    """
    matcher = matcher.strip()
    if not matcher:
        return "*", []
    mapped: list[str] = []
    unmapped: list[str] = []
    for raw in matcher.split("|"):
        token = raw.strip()
        if not token:
            continue
        gemini_tool = _GEMINI_TOOL_MAP.get(token)
        if gemini_tool is None:
            unmapped.append(token)
        elif gemini_tool not in mapped:
            mapped.append(gemini_tool)
    if unmapped:
        return None, unmapped
    if not mapped:
        # Separator-only matcher (e.g. "|") — no real tokens to map, so
        # treat it the same as an empty matcher: all tools ("*").
        return "*", []
    return "|".join(mapped), []


def _ensure_gemini_handler_names(
    handlers: object, event: str, matcher: str, original_matcher: str
) -> list:
    """Normalize handlers for Gemini: synthesize a ``name`` and rescale ``timeout``.

    Two conversions, both keyed off the canonical (Claude/Codex-shaped) handler:

    * **timeout unit.** Claude/Codex hook timeouts are *seconds*; Gemini's are
      *milliseconds*. A numeric ``timeout`` is multiplied by 1000 so a canonical
      ``timeout: 30`` (30s) doesn't become 30ms on Gemini and kill the hook
      before it can run. ``bool`` (an ``int`` subclass) is left alone.
    * **stable name (ownership marker).** Gemini exposes ``/hooks disable
      <name>``, so each handler needs a *distinct* stable name; the
      ``memtomem-`` prefix is also memtomem's ownership marker (ADR-0019), so a
      re-sync can recognize and update its own Gemini rules (issue #1110). The
      name is **always (re)stamped**, overriding any canonical-provided
      ``name`` — memtomem owns the Gemini name. The slug alone is not enough:
      distinct Claude matchers can collapse to one Gemini tool (``Edit`` and
      ``MultiEdit`` both map to ``replace``), which would make two handlers
      share ``memtomem-<event>-replace``. We hash the handler's **canonical
      identity** — the *original* (pre-remap) matcher, its position in the rule,
      and the command — *not* the remapped Gemini matcher. So ``Edit`` and
      ``MultiEdit`` get distinct names even when they run the *same* command,
      and the hash is content-derived → stable across re-syncs (idempotent).
      Two byte-identical canonical rules intentionally share a name: they are
      the same hook, and ``/hooks disable`` should govern both.
    """
    if not isinstance(handlers, list):
        return []
    out: list = []
    # Sanitize the remapped matcher to the Gemini name charset: lifecycle or
    # multi-tool matchers can carry ``|`` / ``*`` / spaces / punctuation, which
    # would leak into ``memtomem-<event>-<slug>-<digest>`` and break
    # ``/hooks disable <name>``. Collapse any run of non-[A-Za-z0-9_.-] to ``-``.
    # Uniqueness still comes from the digest, so the slug is purely cosmetic.
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", matcher or "all").strip("-") or "all"
    for idx, handler in enumerate(handlers):
        if not isinstance(handler, dict):
            continue
        new_handler = dict(handler)
        timeout = new_handler.get("timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            new_handler["timeout"] = timeout * 1000
        command = new_handler.get("command")
        command_str = command if isinstance(command, str) else ""
        # NUL-delimited so the three fields can't be confused with each
        # other (e.g. matcher "a" + command "b" vs matcher "a\x00b").
        identity = f"{original_matcher}\x00{idx}\x00{command_str}"
        digest = hashlib.sha1(identity.encode("utf-8")).hexdigest()[:8]
        new_handler["name"] = f"memtomem-{event}-{slug}-{digest}"
        out.append(new_handler)
    return out


def _remap_for_gemini(contributions: dict) -> tuple[dict, list[str]]:
    """Rewrite canonical (Claude-shaped) hooks into Gemini's settings.json shape.

    Two-stage conversion (verified against gemini-cli writing-hooks.md):
    event names are remapped (``PreToolUse``→``BeforeTool`` …) and, for
    tool-matching events, the matcher tool tokens are remapped
    (``Bash``→``run_shell_command`` …); handlers gain a synthesized
    ``name``. Anything that can't convert faithfully — an event with no
    Gemini equivalent, or a matcher whose tokens don't map to a Gemini tool
    — is dropped and reported in the returned warnings (a hook that can
    never fire is worse than a clear warning).
    """
    warnings: list[str] = []
    src_hooks = contributions.get("hooks", {})
    if not isinstance(src_hooks, dict):
        return {"hooks": {}}, warnings
    out: dict[str, list] = {}
    for event, rules in src_hooks.items():
        gemini_event = _GEMINI_EVENT_MAP.get(event)
        if gemini_event is None:
            warnings.append(
                f"Hook event '{redact_secret_value(event)}' has no Gemini "
                f"equivalent and was dropped. "
                f"Gemini supports: {', '.join(sorted(_GEMINI_EVENT_MAP))}."
            )
            continue
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            matcher = rule.get("matcher", "")
            new_rule = dict(rule)
            if gemini_event in _GEMINI_TOOL_EVENTS:
                mapped_matcher, unmapped = _map_gemini_matcher(matcher)
                if mapped_matcher is None:
                    warnings.append(
                        f"Hook '{_hook_label(event, matcher)}' matcher "
                        f"token(s) {_redact_tokens(unmapped)} have no Gemini tool "
                        f"equivalent; "
                        f"rule dropped (would never fire). Known tools: "
                        f"{', '.join(sorted(set(_GEMINI_TOOL_MAP.values())))}."
                    )
                    continue
                new_rule["matcher"] = mapped_matcher
            new_rule["hooks"] = _ensure_gemini_handler_names(
                rule.get("hooks", []), gemini_event, new_rule.get("matcher", ""), matcher
            )
            out.setdefault(gemini_event, []).append(new_rule)
    return {"hooks": out}, warnings


@dataclass
class CodexSettingsGenerator:
    """Fan out canonical hooks to Codex's ``hooks.json`` (ADR-0010 multi-runtime).

    Codex shares Claude's event names + record shape and accepts
    ``Bash``/``Edit``/``Write`` matchers natively, so the merge is the same
    :func:`_merge_hooks_record` Claude uses — only events Codex lacks
    (``Notification``) are dropped with a warning. Writes a
    dedicated ``hooks.json`` rather than touching the user's ``config.toml``.
    """

    name: str = "codex_settings"

    def is_available(self, project_root: Path) -> bool:
        return (host_home() / ".codex").is_dir() or (project_root / ".codex").is_dir()

    def target_file(self, project_root: Path, scope: str) -> Path | None:
        return _codex_target_file(project_root, scope)

    def canonical_source(self, project_root: Path) -> Path:
        return project_root / CANONICAL_SETTINGS_FILE

    def merge(
        self,
        existing: dict | None,
        contributions: dict,
    ) -> tuple[dict, list[str]]:
        clean, matcher_warnings = _drop_nonstring_matchers(contributions)
        filtered, drop_warnings = _filter_codex_events(clean)
        merged, merge_warnings = _merge_hooks_record(existing, _stamp_status_markers(filtered))
        return merged, matcher_warnings + drop_warnings + merge_warnings


_register(CodexSettingsGenerator())


@dataclass
class GeminiSettingsGenerator:
    """Fan out canonical hooks to Gemini's ``settings.json`` (ADR-0010 multi-runtime).

    Gemini renames events and matches on its own tool names, so canonical
    hooks are remapped via :func:`_remap_for_gemini` (dropping anything that
    can't convert faithfully, with warnings) before the shared additive
    merge. The merge preserves the user's other ``settings.json`` keys and
    their own hook rules.
    """

    name: str = "gemini_settings"

    def is_available(self, project_root: Path) -> bool:
        return (host_home() / ".gemini").is_dir() or (project_root / ".gemini").is_dir()

    def target_file(self, project_root: Path, scope: str) -> Path | None:
        return _gemini_target_file(project_root, scope)

    def canonical_source(self, project_root: Path) -> Path:
        return project_root / CANONICAL_SETTINGS_FILE

    def merge(
        self,
        existing: dict | None,
        contributions: dict,
    ) -> tuple[dict, list[str]]:
        clean, matcher_warnings = _drop_nonstring_matchers(contributions)
        remapped, drop_warnings = _remap_for_gemini(clean)
        merged, merge_warnings = _merge_hooks_record(existing, remapped)
        return merged, matcher_warnings + drop_warnings + merge_warnings


_register(GeminiSettingsGenerator())


@dataclass
class KimiSettingsGenerator:
    """Fan out canonical hooks into Kimi CLI's ``config.toml``.

    Kimi uses TOML rather than JSON, so the shared settings sync path preserves
    the user's config and replaces only a memtomem-managed hooks block.
    """

    name: str = "kimi_settings"

    def is_available(self, project_root: Path) -> bool:
        return host_kimi_home().is_dir() or (project_root / ".kimi").is_dir()

    def target_file(self, project_root: Path, scope: str) -> Path | None:
        return _kimi_target_file(project_root, scope)

    def canonical_source(self, project_root: Path) -> Path:
        return project_root / CANONICAL_SETTINGS_FILE

    def merge(
        self,
        existing: dict | None,
        contributions: dict,
    ) -> tuple[dict, list[str]]:
        existing_text = ""
        if existing and isinstance(existing.get(_KIMI_TOML_TEXT_KEY), str):
            existing_text = existing[_KIMI_TOML_TEXT_KEY]
        clean, matcher_warnings = _drop_nonstring_matchers(contributions)
        hooks_body, warnings = _render_kimi_hooks(clean)
        merged_text = _replace_kimi_managed_block(existing_text, hooks_body)
        return {_KIMI_TOML_TEXT_KEY: merged_text}, matcher_warnings + warnings


_register(KimiSettingsGenerator())


# ── Helpers ─────────────────────────────────────────────────────────


def _is_under_project_root(target: Path, project_root: Path) -> bool:
    """``True`` when *target* would write under *project_root*.

    Uses ``resolve(strict=False)`` so a symlink at ``<project>/.claude``
    pointing into ``~/.claude/`` is treated as the host path it actually
    refers to (review item 4 on PR #484). ``strict=False`` keeps the call
    cheap when the target does not exist yet.
    """
    try:
        resolved_target = target.resolve(strict=False)
        resolved_root = project_root.resolve(strict=False)
        if resolved_target.is_relative_to(resolved_root):
            return True
        # On case-insensitive filesystems (macOS APFS, Windows NTFS), two
        # spellings of project_root differing only in case or Unicode form
        # still name the same directory.
        return any(
            _same_directory(ancestor, resolved_root)
            for ancestor in (resolved_target, *resolved_target.parents)
        )
    except PermissionError:
        raise
    except (OSError, RuntimeError):
        return False


def host_write_targets(project_root: Path, *, scope: str) -> list[Path]:
    """Target paths a settings sync would write *outside* the project root.

    A target counts as a "host write" when its resolved path is not under
    the resolved project root — e.g. ``~/.claude/settings.json`` for the
    ``ClaudeSettingsGenerator``. Used to gate user-scope mutations behind
    confirmation in every front-end (CLI, MCP, Web): a stray
    ``mm context sync --include=settings`` from a worktree must not silently
    edit the real home directory.

    *scope* is the resolved ``hooks.target_scope`` (per ADR-0010 §3); it
    determines which tier each generator's ``target_file`` resolves to.
    Project-tier scopes (``project_shared`` / ``project_local``) yield an
    empty list because writes stay inside the project root.

    Generators whose runtime is unavailable (``is_available()`` is False) or
    that have no canonical source are skipped, so the list mirrors what
    :func:`generate_all_settings` would actually try to write.
    """
    pending: list[Path] = []
    for gen in SETTINGS_GENERATORS.values():
        if not gen.is_available(project_root):
            continue
        if stat_if_present(gen.canonical_source(project_root)) is None:
            continue
        target = gen.target_file(project_root, scope)
        if target is None:
            continue  # no runtime fan-out for this (runtime, scope)
        if not _is_under_project_root(target, project_root):
            pending.append(target)
    return pending


def _safe_load_json(path: Path, *, require_access: bool = False) -> dict | object:
    """Load JSON from *path*, returning :data:`_MALFORMED` on parse error,
    unreadable file, or a valid-JSON root that is not an object.

    With ``require_access``, permission errors propagate to the calling surface.
    The non-dict root case matters: a settings file containing ``[]`` /
    ``"text"`` / ``42`` used to flow into the merge layer and raise
    ``AttributeError`` deep inside it, aborting EVERY runtime instead of
    degrading to one target's ``status="error"`` (#1229).
    ``settings_doctor._load_settings_dict`` and the web ``_compare_hooks``
    already treat non-dict roots as malformed in-band — this brings the
    sync/diff engine in line.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except PermissionError:
        if require_access:
            raise
        return _MALFORMED
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _MALFORMED
    return raw if isinstance(raw, dict) else _MALFORMED


def _load_canonical_settings(path: Path) -> tuple[str, dict] | object:
    """Read the canonical once, returning its text and the object parsed from it.

    As in :func:`_safe_load_json` with ``require_access=True``, permission errors
    propagate and malformed input yields :data:`_MALFORMED`. Here
    the text is kept so Gate A scans the exact buffer that was parsed. A scan
    of a re-serialized value would miss what parsing drops, such as a secret in
    a duplicate key that a later key of the same name shadows.
    """
    try:
        text = path.read_text(encoding="utf-8")
        raw = json.loads(text)
    except PermissionError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _MALFORMED
    return (text, raw) if isinstance(raw, dict) else _MALFORMED


def _scan_canonical_settings(
    text: str,
    *,
    canonical_path: Path,
    project_root: Path,
    surface: str,
) -> FileScan | None:
    """Gate A over the canonical's text; return the blocking scan, or ``None``.

    The scope is ``project_shared`` whatever ``hooks.target_scope`` is: the
    canonical is tracked by git for every target tier, so the fan-out is a
    backstop for that file, like the skills / commands / agents and MCP server
    fan-outs (ADR-0011 §5). There is no ``force_unsafe`` valve.
    """
    scan = scan_text_content(
        text,
        source_path=canonical_path,
        surface=surface,
        scope="project_shared",
        project_root=project_root,
    )
    if scan.decision in ("blocked", "blocked_project_shared"):
        return scan
    return None


def _settings_privacy_block_message(hits: int) -> str:
    """Path-free refusal text for a canonical that Gate A blocked before any write."""
    return (
        f"Gate A: {CANONICAL_SETTINGS_FILE} contains {hits} privacy pattern hit(s); the "
        f"settings fan-out was refused and no runtime settings file was written. The "
        f"canonical is tracked by git, so there is no force bypass at any target tier "
        f"(ADR-0011 §5).\n"
        f"  Remove the secret from {CANONICAL_SETTINGS_FILE}, then re-run "
        f"`mm context sync --include=settings`."
    )


def _settings_privacy_refusal_row(hits: int) -> SettingsSyncResult:
    """Result row for a target refused because the canonical changed mid-sync to a blocked one."""
    return SettingsSyncResult(
        status="error",
        reason=(
            f"Gate A: {CANONICAL_SETTINGS_FILE} changed during this sync and now contains "
            f"{hits} privacy pattern hit(s); this target was not written. There is no force "
            f"bypass (ADR-0011 §5). Remove the secret from {CANONICAL_SETTINGS_FILE}, then "
            f"re-run `mm context sync --include=settings`."
        ),
        reason_code="privacy_blocked",
    )


def settings_file_mtime_ns(path: Path) -> int | None:
    """Nanosecond mtime of a regular file, or None if missing or not a file."""
    info = stat_if_present(path)
    return info.st_mtime_ns if info is not None and stat.S_ISREG(info.st_mode) else None


def _read_with_mtime(
    path: Path, *, require_access: bool = False
) -> tuple[dict | None | object, int]:
    """Read JSON + capture mtime in nanoseconds for concurrent-write guard.

    Returns ``(None, 0)`` when *path* does not exist and
    ``(_MALFORMED, mtime_ns)`` when the file is not valid JSON. Nanosecond
    precision matches :mod:`memtomem.web.hot_reload` and detects
    sub-second writes that ``st_mtime`` (float seconds) misses.
    """
    mtime_ns = settings_file_mtime_ns(path)
    if mtime_ns is None:
        return None, 0
    data = _safe_load_json(path, require_access=require_access)
    return data, mtime_ns


def _read_settings_target(name: str, path: Path) -> tuple[dict | None | object, int]:
    """Read a runtime settings target using that runtime's on-disk format."""
    if name != "kimi_settings":
        return _read_with_mtime(path, require_access=True)
    mtime_ns = settings_file_mtime_ns(path)
    if mtime_ns is None:
        return None, 0
    try:
        text = path.read_text(encoding="utf-8")
        tomllib.loads(text)
    except PermissionError:
        raise
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        # Unreadable / undecodable / unparseable: degrade to the same
        # per-target error status as malformed JSON targets (#1229).
        return _MALFORMED, mtime_ns
    return {_KIMI_TOML_TEXT_KEY: text}, mtime_ns


def _write_json(path: Path, data: dict) -> None:
    """Write *data* as formatted JSON with trailing newline (atomic)."""
    payload = json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    atomic_write_text(path, payload, mode=0o600)


def _write_settings_target(name: str, path: Path, data: dict) -> None:
    if name == "kimi_settings":
        payload = data.get(_KIMI_TOML_TEXT_KEY)
        if not isinstance(payload, str):
            raise TypeError("kimi_settings merge did not return TOML payload")
        atomic_write_text(path, payload, mode=0o600)
        return
    _write_json(path, data)


class _SettingsLinkError(Exception):
    """A symlinked settings target that cannot be written through."""


def _settings_write_destination(path: Path) -> Path:
    """The file a write to *path* must replace so that a symlink survives it.

    ``atomic_write_text`` renames a tempfile onto the path it is given, and a
    rename replaces whatever directory entry is there: a symlink at *path*
    would be swapped for a regular file, and the file it pointed to (often a
    dotfiles copy under version control) would never see the change (#3021).
    Writing to the link's destination instead keeps the link and updates the
    file it names.

    A non-link *path* is returned unchanged, so regular targets keep exactly
    today's behavior. Only the final component matters: a symlinked parent
    directory is already followed by the rename itself.

    A link is written through only when the kernel can follow it to a regular
    file (``os.stat`` on the link), and the destination is then named by
    ``os.path.realpath(strict=True)``. The kernel check is what the runtime
    reading the link will see; realpath alone is not enough on POSIX, where it
    walks links itself instead of asking the kernel: on 3.12 it folds
    ``regular-file/..`` textually and names a file no open() through the link
    would reach, and it walks chains longer than the kernel will follow. Once
    the kernel has followed the link, realpath has no such case left to get
    wrong. A loop fails both (``Path.resolve(strict=False)`` would not do: it
    returns a looping link unchanged on 3.13).

    Raises :class:`_SettingsLinkError` otherwise: a dangling, looping or
    unreachable link, or one that reaches a directory or other non-regular
    file. A dangling link is refused rather than created through, since the
    file it would create is exactly what the textual folding above can get
    wrong.
    """
    if not os.path.islink(path):
        return path
    try:
        reached = os.stat(path)
        destination = Path(os.path.realpath(path, strict=True))
    except PermissionError:
        raise
    except FileNotFoundError:
        raise _SettingsLinkError("it points at a file that does not exist") from None
    except OSError as exc:
        raise _SettingsLinkError(
            f"it could not be followed: {exc.strerror or type(exc).__name__}"
        ) from exc
    if not stat.S_ISREG(reached.st_mode):
        raise _SettingsLinkError("it points at a directory or another non-regular file")
    return destination


class SettingsLinkError(ValueError):
    """A configured settings path is a symbolic link that cannot be written through.

    Raised by :func:`settings_write_path` for the writers other than the sync
    (settings-copy, settings-migrate, the web rule routes, #3023). The message
    names only the configured path: the link's destination can sit anywhere,
    and a surface that shows it would disclose a path outside the project and
    HOME. ``why`` is the reason alone, without any path, for surfaces that name
    the file their own way.
    """

    def __init__(self, path: Path, why: str) -> None:
        self.path = path
        self.why = why
        super().__init__(
            f"{path} is a symbolic link that cannot be written through: {why}. The link "
            f"and the file it points to were left untouched. Fix or remove the link, "
            f"then retry."
        )


def settings_write_path(path: Path) -> Path:
    """The file a write to the configured settings *path* lands on.

    :func:`_settings_write_destination` for the writers that check every leg
    before their first write: a non-link *path* unchanged, a link's
    destination otherwise. Only the final component is followed, as the sync
    follows it. Raises :class:`SettingsLinkError` for a link that cannot be
    written through.
    """
    try:
        return _settings_write_destination(path)
    except _SettingsLinkError as exc:
        raise SettingsLinkError(path, str(exc)) from None


#: How a refusal names each of a project's settings files: fixed text, never
#: a host path (a link's destination can sit outside the project and HOME).
_SETTINGS_FILE_LABELS = {
    "canonical": f"the canonical settings ({CANONICAL_SETTINGS_FILE})",
    "project_shared": "the project_shared tier (.claude/settings.json)",
    "project_local": "the project_local tier (.claude/settings.local.json)",
}


class SettingsAliasError(ValueError):
    """A settings write would land on another settings file of the project.

    A symlinked file is written through to its destination (#3023), so a tier
    linked to the canonical, or to another tier, would let a writer edit that
    file under the wrong role: strip canonical definitions in a migration's
    clean-up, or write the tracked ``project_shared`` file as a private tier,
    past the consent and privacy scan that file gets. ``why`` names the other
    file by its fixed label only.
    """

    def __init__(self, path: Path, other: str) -> None:
        self.path = path
        self.why = (
            f"is the same file as {_SETTINGS_FILE_LABELS[other]} of this project, through "
            f"a symbolic link; writing it would edit that file under another file's "
            f"safeguards, so nothing was written. Replace the link with a regular file"
        )
        super().__init__(f"{path} {self.why}.")


_MAX_ENTRY_SYMLINKS = 40


@dataclass(frozen=True)
class _ResolvedEntry:
    """An addressable filesystem entry anchored at its deepest existing directory.

    ``directory`` is a real existing directory reached with every intermediate
    symlink followed and every existing component normalized to its on-disk name;
    ``tail`` holds the remaining relative components (at least one); ``exists``
    is ``True`` only when the final component itself exists on disk.
    """

    directory: Path
    tail: tuple[str, ...]
    exists: bool


def _fold_entry_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _fold_lock_part(name: str) -> str:
    if _sqlite_helpers.FOLDS_UNICODE_FORMS:
        return unicodedata.normalize("NFC", name).casefold()
    return name.casefold()


def _same_unicode_form(a: str, b: str) -> bool:
    return unicodedata.normalize("NFC", a).casefold() == unicodedata.normalize("NFC", b).casefold()


def _scandir_names(directory: Path) -> list[str] | None:
    try:
        with os.scandir(directory) as it:
            return [entry.name for entry in it]
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return None


def _lstat_if_present(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except PermissionError:
        raise
    except (FileNotFoundError, NotADirectoryError):
        return None


def _stat_if_present(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except PermissionError:
        raise
    except (FileNotFoundError, NotADirectoryError):
        return None


def _same_directory(a: Path, b: Path) -> bool:
    """Whether *a* and *b* refer to the same existing directory."""
    if a.parts == b.parts:
        return _stat_if_present(a) is not None
    sa = _stat_if_present(a)
    sb = _stat_if_present(b)
    if sa is None or sb is None:
        return False
    if not (stat.S_ISDIR(sa.st_mode) and stat.S_ISDIR(sb.st_mode)):
        return False
    if sa.st_ino != 0 and sb.st_ino != 0:
        return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)
    # Inodeless filesystems: compare folded parts on platforms/volumes that fold.
    if len(a.parts) != len(b.parts):
        return False
    return all(_fold_lock_part(pa) == _fold_lock_part(pb) for pa, pb in zip(a.parts, b.parts))


def _canonical_existing_name(directory: Path, name: str, st: os.stat_result) -> str:
    """Return the exact on-disk entry spelling in *directory* matching *name*."""
    entries = _scandir_names(directory)
    if entries is None or name in entries:
        return name
    folded = _fold_entry_name(name)
    for entry_name in entries:
        if _fold_entry_name(entry_name) != folded:
            continue
        entry_stat = _lstat_if_present(directory / entry_name)
        if entry_stat is None:
            continue
        if st.st_ino != 0 and entry_stat.st_ino != 0:
            if (entry_stat.st_dev, entry_stat.st_ino) == (st.st_dev, st.st_ino):
                return entry_name
        else:
            return entry_name
    return name


def _flip_one_char_case(name: str) -> str | None:
    for idx, ch in enumerate(name):
        swapped = ch.swapcase()
        if swapped != ch and len(swapped) == 1 and swapped.casefold() == ch.casefold():
            return name[:idx] + swapped + name[idx + 1 :]
    return None


def _directory_is_case_insensitive(directory: Path) -> bool:
    """Judge *directory*'s case rule from its entries without writing to disk."""
    entries = _scandir_names(directory)
    if entries is not None:
        entry_set = set(entries)
        for existing in sorted(entries):
            alt = _flip_one_char_case(existing)
            if alt is None:
                continue
            if alt in entry_set:
                return False
            return _lstat_if_present(directory / alt) is not None
    cur = directory
    while cur != cur.parent:
        alt = _flip_one_char_case(cur.name)
        parent = cur.parent
        cur_stat = _stat_if_present(cur)
        parent_stat = _stat_if_present(parent)
        if (
            alt is not None
            and cur_stat is not None
            and parent_stat is not None
            and cur_stat.st_dev == parent_stat.st_dev
        ):
            parent_entries = _scandir_names(parent)
            if parent_entries is not None and alt in parent_entries:
                return False
            return _lstat_if_present(parent / alt) is not None
        cur = parent
    return sys.platform in ("darwin", "win32")


def _same_entry_name_in_dir(directory: Path, name1: str, name2: str) -> bool:
    """Whether *name1* and *name2* name the same directory entry inside *directory*."""
    if name1 == name2:
        return True
    folds_unicode = _sqlite_helpers.FOLDS_UNICODE_FORMS
    if name1.casefold() != name2.casefold():
        if not (folds_unicode and _same_unicode_form(name1, name2)):
            return False
    entries = _scandir_names(directory)
    if entries is not None:
        in1 = name1 in entries
        in2 = name2 in entries
        if in1 and in2:
            # Distinct directory entries (e.g. hard links on a case-sensitive
            # volume): replacing one entry leaves the other intact.
            return False
        if in1:
            return _lstat_if_present(directory / name2) is not None
        if in2:
            return _lstat_if_present(directory / name1) is not None
    else:
        e1 = _lstat_if_present(directory / name1) is not None
        e2 = _lstat_if_present(directory / name2) is not None
        if e1 and not e2:
            return False
        if e2 and not e1:
            return False
    if name1.casefold() == name2.casefold():
        return _directory_is_case_insensitive(directory)
    return folds_unicode and _same_unicode_form(name1, name2)


def _resolve_entry(path: Path, *, follow_final: bool = True) -> _ResolvedEntry | None:
    """Resolve *path* component by component to its directory entry.

    Follows every parent-directory symlink (and the final component when
    ``follow_final`` is true) without lexically collapsing ``..`` across
    regular files or missing directories. Returns ``None`` for a symlink loop,
    an ``ENOTDIR`` traversal, or (when ``follow_final`` is true) a target that
    lands on a directory or non-regular file.
    """
    raw = path if path.is_absolute() else Path(os.path.abspath(path))
    anchor = raw.anchor
    if not anchor:
        return None
    cur = Path(anchor)
    root_stat = _lstat_if_present(cur)
    if root_stat is None or not stat.S_ISDIR(root_stat.st_mode):
        return None
    queue = deque(p for p in raw.parts[1:] if p not in ("", "."))
    if not queue:
        return None
    links_followed = 0
    missing_tail: list[str] = []

    while queue:
        part = queue.popleft()
        if not part or part == ".":
            continue
        if missing_tail:
            if part == "..":
                return None
            missing_tail.append(part)
            continue
        if part == "..":
            cur = cur.parent
            continue
        candidate = cur / part
        st = _lstat_if_present(candidate)
        if st is None:
            missing_tail.append(part)
            continue
        if stat.S_ISLNK(st.st_mode) or candidate.is_junction():
            if queue or follow_final:
                links_followed += 1
                if links_followed > _MAX_ENTRY_SYMLINKS:
                    return None
                try:
                    raw_target = os.readlink(candidate)
                except PermissionError:
                    raise
                except (FileNotFoundError, NotADirectoryError):
                    missing_tail.append(part)
                    continue
                if not queue and follow_final and raw_target.endswith(("/", "\\", "/.", "\\.")):
                    return None
                link_target = Path(raw_target)
                if link_target.is_absolute():
                    target_anchor = link_target.anchor
                    if not target_anchor:
                        return None
                    cur = Path(target_anchor)
                    target_parts = [p for p in link_target.parts[1:] if p not in ("", ".")]
                else:
                    target_parts = [p for p in link_target.parts if p not in ("", ".")]
                if not target_parts:
                    if not queue:
                        return None
                    continue
                queue.extendleft(reversed(target_parts))
                continue
            canon_name = _canonical_existing_name(cur, part, st)
            return _ResolvedEntry(cur, (canon_name,), exists=True)
        if stat.S_ISDIR(st.st_mode):
            canon_name = _canonical_existing_name(cur, part, st)
            if not queue:
                if follow_final:
                    return None
                return _ResolvedEntry(cur, (canon_name,), exists=True)
            cur = cur / canon_name
            continue
        if stat.S_ISREG(st.st_mode):
            if queue:
                return None
            canon_name = _canonical_existing_name(cur, part, st)
            return _ResolvedEntry(cur, (canon_name,), exists=True)
        return None

    if missing_tail:
        return _ResolvedEntry(cur, tuple(missing_tail), exists=False)
    if follow_final:
        return None
    if cur == cur.parent:
        return None
    return _ResolvedEntry(cur.parent, (cur.name,), exists=True)


def _same_resolved_entry(a: Path, b: Path) -> bool:
    """Whether *a* and *b* address the same directory entry on disk (or to be created)."""
    entry_a = _resolve_entry(a, follow_final=True)
    entry_b = _resolve_entry(b, follow_final=True)
    if entry_a is None or entry_b is None:
        return False
    if len(entry_a.tail) != len(entry_b.tail) or not entry_a.tail:
        return False
    if not _same_directory(entry_a.directory, entry_b.directory):
        return False
    if not _same_entry_name_in_dir(entry_a.directory, entry_a.tail[0], entry_b.tail[0]):
        return False
    if len(entry_a.tail) == 1:
        return True
    case_insensitive = _directory_is_case_insensitive(entry_a.directory)
    folds_unicode = _sqlite_helpers.FOLDS_UNICODE_FORMS
    for p1, p2 in zip(entry_a.tail[1:], entry_b.tail[1:]):
        if p1 == p2:
            continue
        if case_insensitive and p1.casefold() == p2.casefold():
            continue
        if folds_unicode and _same_unicode_form(p1, p2):
            continue
        return False
    return True


def _resolve_existing_dir(path: Path) -> Path | None:
    """Resolve existing directory *path* through symlinks without failing on loops."""
    raw = path if path.is_absolute() else Path(os.path.abspath(path))
    anchor = raw.anchor
    if not anchor:
        return None
    cur = Path(anchor)
    root_stat = _lstat_if_present(cur)
    if root_stat is None or not stat.S_ISDIR(root_stat.st_mode):
        return None
    queue = deque(p for p in raw.parts[1:] if p not in ("", "."))
    links_followed = 0
    while queue:
        part = queue.popleft()
        if not part or part == ".":
            continue
        if part == "..":
            cur = cur.parent
            continue
        candidate = cur / part
        st = _lstat_if_present(candidate)
        if st is None:
            return None
        if stat.S_ISLNK(st.st_mode) or candidate.is_junction():
            links_followed += 1
            if links_followed > _MAX_ENTRY_SYMLINKS:
                return None
            try:
                raw_target = os.readlink(candidate)
            except PermissionError:
                raise
            except (FileNotFoundError, NotADirectoryError):
                return None
            link_target = Path(raw_target)
            if link_target.is_absolute():
                target_anchor = link_target.anchor
                if not target_anchor:
                    return None
                cur = Path(target_anchor)
                target_parts = [p for p in link_target.parts[1:] if p not in ("", ".")]
            else:
                target_parts = [p for p in link_target.parts if p not in ("", ".")]
            queue.extendleft(reversed(target_parts))
            continue
        if not stat.S_ISDIR(st.st_mode):
            return None
        cur = cur / _canonical_existing_name(cur, part, st)
    return cur


def _same_resolved_directory(a: Path, b: Path) -> bool:
    dir_a = _resolve_existing_dir(a)
    dir_b = _resolve_existing_dir(b)
    if dir_a is None or dir_b is None:
        return False
    return _same_directory(dir_a, dir_b)


def _canonical_lock_path(path: Path) -> Path:
    """Sidecar lock path normalized across directory spellings, parent links, and case."""
    resolved = _resolve_entry(path, follow_final=False)
    if resolved is None:
        return _lock_path_for(path)
    directory = resolved.directory
    if resolved.exists and len(resolved.tail) == 1:
        return _lock_path_for(directory / resolved.tail[0])
    case_insensitive = _directory_is_case_insensitive(directory)
    for part in resolved.tail[:-1]:
        directory = directory / (_fold_lock_part(part) if case_insensitive else part)
    leaf = _fold_lock_part(resolved.tail[-1]) if case_insensitive else resolved.tail[-1]
    return _lock_path_for(directory / leaf)


def check_settings_alias(path: Path, write_path: Path, project_root: Path, role: str) -> None:
    """Refuse a write whose file is another settings file of the project.

    *role* is what *path* is configured as: ``"canonical"``, a tier scope, or
    another runtime name. *write_path* (its destination) is resolved to the
    directory entry its rename replaces (or would create), through every parent
    symlink and under the destination directory's case rules, and compared
    against the project's other settings files — the canonical and the two
    project tiers. :class:`SettingsAliasError` is raised on a match. One rule
    for every pairing, checked before the first write and again under the
    locks.

    The user tier is not among the files compared against: a project-side
    file linked to it lands outside the project, which the host-write gates
    already judge. Leaving it out also keeps this check off ``$HOME``, so a
    worker thread running it reads no ambient home (#2211). A user tier
    linked to a project file is still refused, as *path*.

    When the project is rooted at ``HOME`` (however either is spelled,
    including symlinked ancestors or case differences on a case-insensitive
    volume), the ``user`` and ``project_shared`` tiers name the same
    configured ``.claude/settings.json`` slot rather than a link alias, so that
    pair alone is exempt.
    """
    target_entry = _resolve_entry(write_path, follow_final=True)
    if target_entry is None:
        return
    others = {
        "canonical": project_root / CANONICAL_SETTINGS_FILE,
        "project_shared": resolve_scope_path(project_root, "project_shared"),
        "project_local": resolve_scope_path(project_root, "project_local"),
    }
    user_at_project_root = role == "user" and _same_resolved_directory(
        path.parent.parent, project_root
    )
    for other, other_path in others.items():
        if other == role:
            continue
        if user_at_project_root and other == "project_shared":
            continue
        if _same_resolved_entry(write_path, other_path):
            raise SettingsAliasError(path, other)


def settings_lock_paths(*legs: tuple[Path, Path]) -> list[Path]:
    """Sidecar lock paths for settings writes, in the order to take them.

    Each leg is ``(configured path, write path)``. The configured path's
    sidecar is the key every writer of that path takes; a symlinked leg also
    takes its destination's, which is the key a writer configured with the
    destination takes, so two paths aliasing one file exclude each other.
    Keys are normalized across directory spellings, parent-directory symlinks,
    and destination-directory case rules, then sorted and de-duplicated so
    every holder acquires in one global order with no self-deadlock or wait
    cycle.
    """
    return sorted(
        {_canonical_lock_path(path) for leg in legs for path in leg},
        key=str,
    )


def _lock_unavailable_warning(configured: tuple[Path, ...], retry_hint: str) -> str:
    """Warning for a sidecar lock that could not be established.

    ``_file_lock`` raises ``OSError`` when the lock's file or directory cannot
    be made or opened. A symlinked leg's sidecar sits beside the link's
    destination, often in a dotfiles repository, which makes that directory a
    new place for it to fail (#3023). The text names the configured paths only.
    """
    return (
        f"a settings lock file could not be created or opened beside "
        f"{' / '.join(str(p) for p in configured)} or the file a symbolic link there "
        f"points to; nothing was written. Fix that directory, then retry. {retry_hint}"
    )


def _moved_leg_warning(
    legs: tuple[tuple[Path, Path, str], ...], retry_hint: str, project_root: Path
) -> str | None:
    """Why the legs cannot be written now, read again under their locks.

    Each leg is ``(configured path, planned write path, role)``, *role* being
    ``"canonical"`` or a tier scope. A link that no longer names the planned
    file names one whose sidecar is not held (and which no host gate judged);
    one that can no longer be written through would be replaced; a leg that
    now lands on another settings file of the project
    (:func:`check_settings_alias`, which reads every link again) would be
    written under the wrong file's safeguards. Either way nothing is written.
    ``None`` when every leg still names its planned file.
    """
    for configured, planned, role in legs:
        try:
            current = settings_write_path(configured)
        except SettingsLinkError as exc:
            return f"{exc} Nothing was written."
        if current != planned:
            return (
                f"{configured} was repointed while this write waited for its lock; "
                f"nothing was written. {retry_hint}"
            )
        try:
            check_settings_alias(configured, current, project_root, role)
        except SettingsAliasError as exc:
            return str(exc)
    return None


def _normalize_settings_target(name: str, data: dict) -> str:
    if name == "kimi_settings":
        payload = data.get(_KIMI_TOML_TEXT_KEY)
        return payload if isinstance(payload, str) else ""
    return json.dumps(data, sort_keys=True)


# ── Fan-out: canonical → runtimes ───────────────────────────────────


def generate_all_settings(
    project_root: Path,
    *,
    scope: str,
    allow_host_writes: bool = False,
    surface: str = "cli_context_sync",
) -> dict[str, SettingsSyncResult]:
    """Fan out ``.memtomem/settings.json`` to registered runtimes.

    *scope* is the resolved ``hooks.target_scope`` (per ADR-0010 §3) and
    is required keyword-only — every caller (CLI, MCP, Web) is expected
    to resolve it from its own config layer rather than have this
    function lazy-load ``Mem2MemConfig`` (which would trigger the
    auto-discover migration as a side effect, see
    ``feedback_doctor_no_migration_loader``).

    ``allow_host_writes`` defaults to ``False`` so any caller — CLI, MCP
    server, or Web route — that does not first prompt the user is
    automatically refused for targets that resolve outside *project_root*
    (e.g. ``~/.claude/settings.json`` when ``scope="user"``). Refused
    generators come back with ``status="needs_confirmation"`` and
    ``reason`` containing the host path; callers decide how to surface
    that. Passing ``allow_host_writes=True`` after acknowledgement (CLI
    ``--yes``, MCP ``allow_host_writes=True``, Web confirmation modal)
    restores the previous behavior. Project-scope writes (``scope`` is
    ``project_shared`` or ``project_local``) stay inside the project
    root and never trigger the gate.

    A caller that dispatched this through :func:`abandon_sync_on_exit` can
    give up while the work is still running (a web route's ``asyncio.timeout``
    cannot cancel the worker thread it is waiting on). The flag it sets is
    read between targets and once more just before each write, so every
    target still short of that last check comes back ``status="aborted"``
    rather than being written behind the failed response (#2218). At most one
    target — the one already past its check — can still write.

    Gate A scans the canonical's text (ADR-0011 §5, #3343) at two points.
    Before the first target that would take a lock, a hit raises
    :class:`~memtomem.context.privacy_scan.PrivacyBlockedError`: nothing has
    been written and no sidecar lock created, and every surface translates it
    (*surface* names the caller in the privacy audit record). The canonical is
    re-read under each target's lock (#1281) and that text is scanned again,
    since it is what gets merged; a hit there means the canonical changed
    mid-sync, so targets already written stay written and this target and
    every later one come back ``status="error"`` with
    ``reason_code="privacy_blocked"``. This is fail-fast on the initial state,
    not a transaction across concurrent edits.
    """
    results: dict[str, SettingsSyncResult] = {}
    # Hit count of the first under-lock Gate A block; every later target is
    # refused with it, without scanning or locking again.
    privacy_refused_hits: int | None = None
    preflight_done = False

    def _abandoned() -> SettingsSyncResult:
        return SettingsSyncResult(
            status="aborted",
            reason="the sync was abandoned by its caller (request timeout or "
            "cancellation) before this target was written; the target settings "
            "file was left untouched. Re-run "
            "`mm context sync --include=settings` to retry.",
        )

    # One shared deadline for ALL per-target sidecar-lock *waits*, so lock
    # contention across the whole call — not per target — is bounded by
    # ``_SETTINGS_LOCK_BUDGET_S``. With N runtimes a per-target bound would let
    # the cumulative wait reach ``N × bound`` and overrun the web handler's 60s
    # ``asyncio.timeout`` (#1145 review). Each target waits only the time left
    # on this budget.
    #
    # The budget bounds waiting only — a target that holds its lock is not on
    # any deadline. What stops it writing behind a caller that already gave up
    # is the ``_sync_is_abandoned`` check between targets and before the write
    # (#2218); what keeps the one write that can still slip through — a
    # cancellation landing inside Step 4 — pointed at the caller's own target
    # is the ``pinned_host_homes`` snapshot (#2211).
    lock_deadline = time.monotonic() + _SETTINGS_LOCK_BUDGET_S

    for name, gen in SETTINGS_GENERATORS.items():
        # Checked before the availability probe so an abandoned sync stops
        # touching the filesystem entirely — including the parent directory
        # and sidecar that acquiring a target's lock would create.
        if _sync_is_abandoned():
            results[name] = _abandoned()
            continue
        if privacy_refused_hits is not None:
            results[name] = _settings_privacy_refusal_row(privacy_refused_hits)
            continue

        if not gen.is_available(project_root):
            results[name] = SettingsSyncResult(
                status="skipped",
                reason=(f"{name} runtime not installed (target dir missing)"),
            )
            continue

        canonical_path = gen.canonical_source(project_root)
        if stat_if_present(canonical_path) is None:
            results[name] = SettingsSyncResult(
                status="skipped",
                reason="no canonical source (.memtomem/settings.json)",
            )
            continue

        loaded = _load_canonical_settings(canonical_path)
        if loaded is _MALFORMED:
            results[name] = SettingsSyncResult(
                status="error",
                reason=f"{canonical_path} is not valid JSON (or not a JSON object). "
                f"Fix the file manually.",
            )
            continue
        canonical_text, contributions = loaded  # type: ignore[misc]

        target_path = gen.target_file(project_root, scope)
        if target_path is None:
            results[name] = SettingsSyncResult(
                status="skipped",
                reason=f"{name} has no fan-out target for scope {scope!r}",
            )
            continue
        # The file this target's write will land on: the target itself, or the
        # destination of a symlink at it (#3021). The gate judges it, and its
        # sidecar is locked beside the target's. A link that cannot be written
        # through falls back to the target here and is reported under the lock.
        role = scope if name == "claude_settings" else name
        link_valid = True
        try:
            planned_path = _settings_write_destination(target_path)
        except _SettingsLinkError:
            planned_path = target_path
            link_valid = False
        if not allow_host_writes and not _is_under_project_root(planned_path, project_root):
            results[name] = SettingsSyncResult(
                status="needs_confirmation",
                reason=(
                    f"{target_path} is outside the project root; pass "
                    f"allow_host_writes=True after confirming with the user."
                ),
                target=target_path,
            )
            continue
        if link_valid:
            try:
                check_settings_alias(target_path, planned_path, project_root, role)
            except SettingsAliasError as exc:
                results[name] = SettingsSyncResult(
                    status="error",
                    reason=str(exc),
                    reason_code="settings_link_aliases_settings",
                )
                continue

        # Gate A preflight, once, on the first target that gets this far: every
        # earlier target took an early exit above, so raising here leaves every
        # settings file untouched and no sidecar created. It scans the same text
        # this iteration parsed.
        if not preflight_done:
            blocked = _scan_canonical_settings(
                canonical_text,
                canonical_path=canonical_path,
                project_root=project_root,
                surface=surface,
            )
            if blocked is not None:
                raise PrivacyBlockedError(
                    _settings_privacy_block_message(blocked.hits_count),
                    blocked=blocked,
                    scope="project_shared",
                    kind="hook rule",
                    artifact_name=None,
                )
            preflight_done = True

        # Steps 0-4 run under cross-process sidecar locks so a separate
        # process (a CLI ``mm context sync`` / the MCP server) or the Web UI
        # cannot land a write between the mtime recheck (Step 3) and the atomic
        # rename inside ``_write_json`` (Step 4) and silently drop a concurrent
        # writer's hook rule (issue #1123 B3-3). This is the same sidecar-file
        # ``portalocker`` primitive skills uses; ``_write_json`` →
        # ``atomic_write_text`` is itself lock-free, so calling it under the held
        # lock does not self-deadlock. The target's own sidecar is the key every
        # other writer of that path takes; a symlinked target also takes its
        # destination's, which is the key a writer configured with the
        # destination path takes, so two paths aliasing one file still exclude
        # each other. Both are taken in sorted order, as the two-file writers
        # (settings-copy, settings-migrate) take theirs, and released before
        # the next target. The ``st_mtime_ns`` recheck is KEPT as a second
        # layer: it still catches a non-gateway direct disk edit that bypasses
        # the sidecar lock entirely.
        lock_paths = settings_lock_paths((target_path, planned_path))
        try:
            # Every acquire waits only the time left on the shared budget (not
            # a fresh bound per target or per lock). A 0.0 means the budget is
            # spent → one non-blocking attempt: acquire iff free, else abort.
            with contextlib.ExitStack() as held_locks:
                for lock_path in lock_paths:
                    lock_timeout = max(0.0, lock_deadline - time.monotonic())
                    held_locks.enter_context(_file_lock(lock_path, timeout=lock_timeout))
                # Waiting for this lock is the longest a target can take, so
                # it is where a caller most plausibly gave up. ``continue``
                # releases the lock on the way out (#2218).
                if _sync_is_abandoned():
                    results[name] = _abandoned()
                    continue

                # Step 0: re-read the canonical under the target lock (#1281).
                # The pre-lock read above only decides the no-write early
                # exits (skipped / error / needs_confirmation) WITHOUT
                # touching this target's sidecar lock — a no-canonical or
                # unconfirmed-host-write invocation must never create or
                # contend on a host lock file. The merge, however, must
                # derive its contributions from a read that happens-after
                # the lock acquire: ``settings-copy`` (cross-project per-hook
                # copy) writes the canonical strictly before the tier file
                # while holding both sidecar locks, so without this re-read
                # a sync that captured a stale canonical and then waited on
                # this lock would prune the freshly stamped, owned tier rule
                # as "no longer emitted". Same-literal statuses keep every
                # stable state's result shape unchanged.
                if stat_if_present(canonical_path) is None:
                    results[name] = SettingsSyncResult(
                        status="skipped",
                        reason="no canonical source (.memtomem/settings.json)",
                    )
                    continue
                loaded_locked = _load_canonical_settings(canonical_path)
                if loaded_locked is _MALFORMED:
                    results[name] = SettingsSyncResult(
                        status="error",
                        reason=f"{canonical_path} is not valid JSON (or not a JSON object). "
                        f"Fix the file manually.",
                    )
                    continue
                canonical_text, contributions = loaded_locked  # type: ignore[misc]
                # Gate A on the text this target merges. The preflight passed,
                # so a hit means the canonical changed while this sync ran.
                blocked = _scan_canonical_settings(
                    canonical_text,
                    canonical_path=canonical_path,
                    project_root=project_root,
                    surface=surface,
                )
                if blocked is not None:
                    privacy_refused_hits = blocked.hits_count
                    results[name] = _settings_privacy_refusal_row(privacy_refused_hits)
                    continue

                # The file Steps 1-4 read, recheck and write, taken again
                # under the locks: a link repointed while this sync waited
                # names a file whose sidecar it does not hold and the gate did
                # not judge, so that target is aborted. The reason names only
                # the configured path: the destination can sit anywhere, and
                # the web surface does not scrub paths outside HOME.
                try:
                    write_path = _settings_write_destination(target_path)
                except _SettingsLinkError as exc:
                    results[name] = SettingsSyncResult(
                        status="error",
                        reason=f"{target_path} is a symbolic link that cannot be "
                        f"written through: {exc}. The link and the file it points "
                        f"to were left untouched. Fix or remove the link, then "
                        f"re-run `mm context sync --include=settings`.",
                    )
                    continue
                if write_path != planned_path:
                    results[name] = SettingsSyncResult(
                        status="aborted",
                        reason=f"{target_path} was repointed while this sync waited "
                        f"for its lock; nothing was written. Re-run "
                        f"`mm context sync --include=settings` to retry.",
                    )
                    continue
                try:
                    check_settings_alias(target_path, write_path, project_root, role)
                except SettingsAliasError as exc:
                    results[name] = SettingsSyncResult(
                        status="error",
                        reason=str(exc),
                        reason_code="settings_link_aliases_settings",
                    )
                    continue

                # Step 1: read existing + capture mtime (ns)
                existing_raw, existing_mtime_ns = _read_settings_target(name, write_path)
                if existing_raw is _MALFORMED:
                    syntax_label = "TOML" if name == "kimi_settings" else "JSON"
                    results[name] = SettingsSyncResult(
                        status="error",
                        reason=f"{target_path} is not valid {syntax_label} "
                        f"(or not an object). Fix the file manually, then re-run "
                        f"`mm context sync --include=settings`.",
                    )
                    continue
                existing: dict | None = existing_raw  # type: ignore[assignment]

                # Step 2: merge in memory. A structurally unusable target
                # value (e.g. array-format hooks) degrades to this target's
                # error status — the file is never rewritten (#1229).
                try:
                    merged, warnings = gen.merge(existing, contributions)
                except MalformedSettingsError as exc:
                    results[name] = SettingsSyncResult(
                        status="error",
                        reason=f"{target_path}: {exc}. Fix the file manually, "
                        f"then re-run `mm context sync --include=settings`.",
                    )
                    continue

                # Step 3: mtime check (concurrent-write guard)
                current_mtime_ns = settings_file_mtime_ns(write_path)
                if current_mtime_ns is not None and current_mtime_ns != existing_mtime_ns:
                    results[name] = SettingsSyncResult(
                        status="aborted",
                        reason=f"{target_path} was modified by another "
                        f"process during merge. Re-run "
                        f"`mm context sync --include=settings` to retry.",
                    )
                    continue

                # The reread and merge above can take long enough for the
                # caller to give up in between, so re-check rather than trust
                # the pre-lock answer. This is the last point a write can be
                # suppressed; a cancellation arriving after it is the residual
                # race the pinned homes cover instead (#2218).
                if _sync_is_abandoned():
                    results[name] = _abandoned()
                    continue

                # Step 4: write
                _write_settings_target(name, write_path, merged)
                results[name] = SettingsSyncResult(
                    status="ok",
                    warnings=warnings,
                    target=target_path,
                )
        except TimeoutError:
            # Another process held the lock past the shared budget. Abort this
            # target cleanly so the (possibly thread-offloaded) caller never
            # blocks indefinitely (#1145 review). This bounds the *wait* only;
            # suppressing the write a target would otherwise land behind an
            # abandoned caller is the ``_sync_is_abandoned`` check's job
            # (#2218), and pointing the residual one at the caller's own
            # target is the pinned host homes' (#2211).
            results[name] = SettingsSyncResult(
                status="aborted",
                reason=f"{target_path}: another process held the lock past the "
                f"{_SETTINGS_LOCK_BUDGET_S:g}s acquisition budget. Re-run "
                f"`mm context sync --include=settings` to retry.",
            )
            continue

    return results


def diff_settings(
    project_root: Path,
    *,
    scope: str,
) -> dict[str, SettingsSyncResult]:
    """Dry-run: compute what :func:`generate_all_settings` would do.

    *scope* is the resolved ``hooks.target_scope`` (ADR-0010 §3); see
    :func:`generate_all_settings` for the rationale on why callers pass
    this in rather than having it lazy-loaded here.
    """
    results: dict[str, SettingsSyncResult] = {}

    for name, gen in SETTINGS_GENERATORS.items():
        if not gen.is_available(project_root):
            results[name] = SettingsSyncResult(
                status="skipped",
                reason=f"{name} runtime not installed",
            )
            continue

        canonical_path = gen.canonical_source(project_root)
        if stat_if_present(canonical_path) is None:
            results[name] = SettingsSyncResult(
                status="skipped",
                reason="no canonical source",
            )
            continue

        raw = _safe_load_json(canonical_path, require_access=True)
        if raw is _MALFORMED:
            results[name] = SettingsSyncResult(
                status="error",
                reason=f"{canonical_path} is not valid JSON (or not a JSON object)",
            )
            continue
        contributions: dict = raw  # type: ignore[assignment]

        target_path = gen.target_file(project_root, scope)
        if target_path is None:
            results[name] = SettingsSyncResult(
                status="skipped",
                reason=f"{name} has no fan-out target for scope {scope!r}",
            )
            continue
        existing_raw, _ = _read_settings_target(name, target_path)
        if existing_raw is _MALFORMED:
            syntax_label = "TOML" if name == "kimi_settings" else "JSON"
            results[name] = SettingsSyncResult(
                status="error",
                reason=f"{target_path} is not valid {syntax_label} (or not an object)",
            )
            continue
        existing: dict | None = existing_raw  # type: ignore[assignment]

        try:
            merged, warnings = gen.merge(existing, contributions)
        except MalformedSettingsError as exc:
            results[name] = SettingsSyncResult(
                status="error",
                reason=f"{target_path}: {exc}",
            )
            continue

        if existing is not None:
            existing_norm = _normalize_settings_target(name, existing)
            merged_norm = _normalize_settings_target(name, merged)
            if existing_norm == merged_norm:
                status = "in sync"
            else:
                status = "out of sync"
        else:
            status = "missing target"

        results[name] = SettingsSyncResult(
            status=status,
            warnings=warnings,
            target=target_path,
        )

    return results


# sync is the same operation as generate for settings
sync_all_settings = generate_all_settings


__all__ = [
    "CANONICAL_SETTINGS_FILE",
    "ClaudeSettingsGenerator",
    "CodexSettingsGenerator",
    "GeminiSettingsGenerator",
    "KimiSettingsGenerator",
    "MalformedSettingsError",
    "HostHomes",
    "SETTINGS_GENERATORS",
    "SettingsGenerator",
    "SettingsSyncResult",
    "abandon_sync_on_exit",
    "host_home",
    "host_kimi_home",
    "pinned_host_homes",
    "resolve_scope_path",
    "diff_settings",
    "generate_all_settings",
    "host_write_targets",
    "sync_all_settings",
]
