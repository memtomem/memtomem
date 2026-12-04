"""Tool: mem_do — meta-tool that routes to any registered action."""

from __future__ import annotations

import difflib

from memtomem.server import _CORE_TOOLS, mcp
from memtomem.server.context import CtxType
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import ACTIONS, validate_action_params

# Common aliases for discoverability — maps intuitive names to actual actions
_ALIASES: dict[str, str] = {
    "health": "eval",
    "health_report": "eval",
    "health_check": "watchdog",
    "suggest": "search_suggest",
    "history": "search_history",
    "namespace_get": "ns_get",
    "namespace_set": "ns_set",
    "namespace_list": "ns_list",
    "namespace_delete": "ns_delete",
    "namespace_rename": "ns_rename",
    "namespace_assign": "ns_assign",
    "namespace_update": "ns_update",
    "tag_auto": "auto_tag",
    "orphans": "cleanup_orphans",
}


@mcp.tool()
@tool_handler
async def mem_do(
    action: str,
    params: dict | None = None,
    ctx: CtxType = None,
) -> str:
    """Execute a memtomem action by name.

    This is the gateway to all advanced memtomem features beyond the
    core tools (search, add, index, recall, status, stats, list, read).

    action="help" lists every action grouped by category;
    params={"action": "<name>"} shows one action's parameters, and
    params={"category": "<name>"} a whole category with its usage notes.

    Common aliases resolve automatically (e.g. "orphans" →
    "cleanup_orphans", "health" → "eval").

    Args:
        action: The action name (e.g. "session_start", "tag_list", "help")
        params: Optional dict of parameters for the action
    """
    if len(action) > _MAX_NAME_LEN:
        return f"Error: unknown action {_too_long(action)} {_LIST_ALL}"
    if not action or not action.strip():
        return "Error: action name cannot be empty. Use action='help' to list all."

    if _normalize(action) == "help":
        help_params = params or {}
        unknown = sorted(str(k) for k in help_params if k not in ("action", "category"))
        if unknown:
            return (
                f"Error: help takes only 'action' or 'category', not {_list_names(unknown)}. "
                f"{_LIST_ALL}"
            )
        category = help_params.get("category")
        target_action = help_params.get("action")
        # ``None`` is an omitted selector (clients send null for unset fields).
        for key, value in (("action", target_action), ("category", category)):
            if value is not None and not isinstance(value, str):
                return f"Error: help '{key}' must be a string. {_LIST_ALL}"
        return _help(category, action=target_action)

    resolved = resolve_action(action)
    if resolved is None:
        return f"Error: unknown action '{action}'.{_unknown_action_hint(action)} {_LIST_ALL}"
    info = ACTIONS[resolved]

    kwargs = dict(params) if params else {}
    kwargs["ctx"] = ctx

    def _bad_parameter(exc: Exception | str) -> str:
        return (
            f"Error: invalid parameter for action '{resolved}' — {exc}. "
            f'Use action=\'help\' with params={{"action": "{resolved}"}} for its parameters.'
        )

    # No registered parameter name is this long, so a key that is cannot bind; say
    # so by its length rather than echo it through ``Signature.bind``'s message.
    longest = max((len(k) for k in kwargs if isinstance(k, str)), default=0)
    if longest > _MAX_NAME_LEN:
        return _bad_parameter(
            f"a parameter name is {longest} characters; "
            f"registered names are at most {_MAX_NAME_LEN}"
        )
    try:
        # Scoped to validation alone.  Widening it over ``info.fn`` would
        # rewrite every ``ValueError`` a tool body raises for its own reasons
        # (range checks, timestamp parsing, reviewer/decision validation) into
        # a caller-input error, hiding it from ``@tool_handler`` and making an
        # internal failure indistinguishable from a bad parameter.  Both
        # exception types are still caught *here*: ``validate_action_params``
        # ends in ``Signature.bind``, which reports an unknown or missing
        # parameter as a ``TypeError``, and that is the same caller mistake the
        # dispatch guard below describes.
        kwargs = validate_action_params(info, kwargs)
    except ValueError as exc:
        # Registered tool bodies historically use the lower-case prefix for
        # literal-boolean refusals; keep that wire contract while moving the
        # guard in front of every action.
        return f"error: {exc}"
    except TypeError as exc:
        return _bad_parameter(exc)
    try:
        return await info.fn(**kwargs)
    except TypeError as exc:
        # A tool body's own text can carry whatever it was given, so it is cut;
        # the binding errors above are already bounded by the name limit.
        return _bad_parameter(_cut_detail(str(exc)))


#: Narrative that does not fit in a one-line action description and must not
#: live in the server ``instructions`` (clients truncate that text when they
#: render it into the prompt — the tail was being cut off in every mode).
#: A note is only rendered when the caller asks for that category, so it is
#: paid per response instead of on every prompt; it is still budgeted, see
#: ``test_category_notes_fit_their_own_budget``.
#:
#: These notes must stay **mode-neutral**. ``ACTIONS`` is populated regardless
#: of tool-mode pruning and ``_help`` has no mode awareness, so a bare
#: ``mem_batch_add`` here would name a tool that does not exist in core mode.
#: Always spell non-core calls as ``mem_do(action="...", params={...})``.
_CATEGORY_NOTES: dict[str, str] = {
    "sessions": """\
Starting a session with an agent_id changes where writes go.

mem_do(action="session_start", params={"agent_id": "planner"}) binds that
agent. Four paths then inherit the agent scope when they are called without an
explicit namespace=: mem_add, mem_index, and the batch_add and fetch actions.
They write to "agent-runtime:planner". Other ingestion paths do NOT inherit it
— the Notion and Obsidian importers keep defaulting to their own "notion" and
"obsidian" namespaces.
Omitting agent_id, or passing the reserved id "default", binds no agent: writes
route exactly as they would with no session at all.

To write somewhere else while an agent is bound, pass namespace= on the write
call itself (e.g. namespace="shared"). namespace= on session_start re-points
the session *record* only — it does not become the inherited write namespace,
so it will not redirect a single later write.

Reads are not symmetric. mem_search reads from the current namespace, so a note
written into an agent scope is not in its default results; use
mem_do(action="agent_search") to read inside the agent scope.

That read resolves its scope in order: an explicit agent_id parameter, then the
session's bound agent, then the current namespace, and only if none of those is
set does it search unpinned. An unbound session therefore does not by itself
mean an unpinned search — it removes the second step, nothing more.

CLI sessions are separate from these, and only "mm add" inherits them: "mm
session start --agent-id planner" parks its session id in
~/.memtomem/.current_session, and a later "mm add" re-reads it and writes to
"agent-runtime:planner" unless given its own --namespace.

Project context comes from the server's working directory. A stdio server a
host started elsewhere has none: mem_do(action="project_bind",
params={"project_root": "<absolute project root>"}) pins it, once per process,
to a project whose tier is registered.
""",
    "multi_agent": """\
Typical flow: mem_do(action="session_start", params={"agent_id": "planner"})
→ mem_do(action="agent_search") or mem_do(action="agent_share")
→ mem_do(action="session_end"). Full parameter forms below.
mem_do(action="agent_register", params={"agent_id": "planner"}) is optional —
it records agent metadata and sets up shared scopes; session_start and scoped
search work without it.

Per-project teams (several teams against one server): prefix the project onto
the agent_id (agent_id="projA-planner") for private memory, and keep
team-shared notes in a per-project bucket —
  write: mem_do(action="agent_share",
                params={"chunk_id": "...", "target": "shared:projA"})
  read:  mem_do(action="agent_search",
                params={"query": "...", "shared_namespace": "shared:projA"})
See ADR-0028.

agent_search with no agent_id, no session agent and no current namespace does
not fail, though include_shared=false is refused there, and it does not sweep
every namespace either: it runs UNPINNED, and the system-namespace filter then
hides, by default, exactly the scopes you were probably after
("agent-runtime:" and "archive:"), while default / shared / custom namespaces
are still searched. That filter is an exclusion list the operator can change
(search.system_namespace_prefixes): extra prefixes hide more, an empty list
hides nothing, so a customized server may reach wider or narrower scopes. Pass
agent_id, or start an agent-bound session first, when you mean to search one
agent's scope.

"agent-runtime:<id>" is a routing scope, not an access boundary — anything
that can call the server can read it.
""",
}


_LIST_ALL = "Use action='help' to list all."

#: Categories that no longer exist, mapped to where each of their actions went,
#: so a caller who learned the old name is told where to look instead of getting
#: a bare "Unknown category". Remove an entry one release after the release that
#: first ships it. A retired name must not become a live category again
#: (``test_no_retired_category_is_live``): the live one would be unreachable.
_RETIRED_CATEGORIES: dict[str, dict[str, list[str]]] = {
    "advanced": {
        "admin": ["config", "embedding_reset", "reset", "version"],
        "data": ["export", "import"],
        "analytics": ["conflict_check"],
        "maintenance": ["importance_scan"],
    },
    "ingest": {"importers": ["hermes_mirror_apply", "ingest"]},
}


def _retired_category(name: str) -> str | None:
    """Where the actions of retired category *name* went, or ``None``."""
    moved = _RETIRED_CATEGORIES.get(name)
    if moved is None:
        return None
    parts = [
        f'{", ".join(actions)} in mem_do(action="help", params={{"category": "{dest}"}})'
        for dest, actions in moved.items()
    ]
    return f"'{name}' is no longer a category; its actions moved: {'; '.join(parts)}."


#: A one-line pointer, on a category's help page, to an action registered in
#: another category whose name suggests it belongs here. The target's category
#: is read from the registry when the page renders, so a later move cannot leave
#: the pointer naming the wrong page. This is not a category note: a note holds
#: narrative moved out of the server instructions and needs a pointer back from
#: them (``test_instructions_point_at_every_category_note``); naming one action
#: does not.
_CATEGORY_SEE_ALSO: dict[str, tuple[str, str]] = {
    "context": (
        "context_compose",
        "assembles Pinned Context; the actions here detect agent configuration files "
        "and show their sync status",
    ),
}

#: Longer names are refused before any work on them. Normalising, matching and
#: echoing all cost time and memory in proportion to the name, and a registered
#: name is a short identifier (``test_every_registered_name_fits_the_limit``).
_MAX_NAME_LEN = 64


def _too_long(action: str) -> str:
    return f"(name is {len(action)} characters; registered names are at most {_MAX_NAME_LEN})."


#: How many unknown parameter names an error lists before counting the rest.
_MAX_LISTED_NAMES = 5

#: How much of a tool body's ``TypeError`` text an error passes on.
_MAX_ERROR_DETAIL = 300


def _cut_detail(text: str) -> str:
    """*text* up to ``_MAX_ERROR_DETAIL`` characters, then its length."""
    if len(text) <= _MAX_ERROR_DETAIL:
        return text
    return f"{text[:_MAX_ERROR_DETAIL]}… ({len(text)} characters)"


def _list_names(names: list[str]) -> str:
    """*names* for an error: at most ``_MAX_LISTED_NAMES``, each over
    ``_MAX_NAME_LEN`` described by its length instead of echoed."""
    shown = [
        n if len(n) <= _MAX_NAME_LEN else f"<a name of {len(n)} characters>"
        for n in names[:_MAX_LISTED_NAMES]
    ]
    rest = len(names) - len(shown)
    return ", ".join(shown) + (f" and {rest} more" if rest else "")


def _normalize(action: str) -> str:
    """The spelling-only variants of one name: surrounding space, case, dashes."""
    return action.strip().lower().replace("-", "_")


def resolve_action(action: str) -> str | None:
    """The registered action *action* names, or ``None``.

    Dispatch and ``help`` both go through here, so a name that runs is exactly a
    name whose help can be read. Spelling variants of an action or an alias
    resolve. A ``mem_`` prefix is dropped only when what remains is a registered
    action, never an alias: ``mem_tag_list`` is the tool ``tag_list`` registers,
    while ``mem_health`` is no tool at all and must not run ``eval``.
    """
    for name in (action, _normalize(action)):
        if name in ACTIONS:
            return name
        if name in _ALIASES:
            return _ALIASES[name]
    bare = _normalize(action).removeprefix("mem_")
    return bare if bare in ACTIONS else None


def _unknown_action_hint(action: str) -> str:
    """What to tell a caller whose *action* resolves to nothing: a core tool and
    a category of that name are named outright; otherwise near spellings."""
    name = _normalize(action).removeprefix("mem_")
    notes = []
    if f"mem_{name}" in _CORE_TOOLS - {"mem_do"}:
        notes.append(f" mem_{name} is a core tool: call it directly, not through mem_do.")
    if any(info.category == name for info in ACTIONS.values()):
        notes.append(
            f" '{name}' is a category: use action='help' with "
            f'params={{"category": "{name}"}} to see its actions.'
        )
    retired = _retired_category(name)
    if retired:
        notes.append(f" {retired}")
    if notes:
        return "".join(notes)
    suggestions = _similar_actions(name) if name else []
    return f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""


def _similar_actions(name: str, limit: int = 3) -> list[str]:
    """Registered actions near *name*: a shared prefix first, then containment,
    then close spellings. An alias counts as the action it names, ranked after
    the registered names of its tier."""
    names = {**{a: a for a in ACTIONS}, **_ALIASES}

    def ranked(keys: list[str]) -> list[str]:
        return sorted(keys, key=lambda k: (k not in ACTIONS, k))

    found: list[str] = []

    def take(keys: list[str]) -> None:
        for key in keys:
            if names[key] not in found:
                found.append(names[key])

    take(ranked([k for k in names if k.startswith(name) or name.startswith(k)]))
    take(ranked([k for k in names if name in k or k in name]))
    if len(found) < limit:
        take(difflib.get_close_matches(name, list(names), n=limit, cutoff=0.75))
    return found[:limit]


def _help(category: str | None = None, *, action: str | None = None) -> str:
    """Generate action catalog."""
    if action:
        if len(action) > _MAX_NAME_LEN:
            return f"Unknown action {_too_long(action)} {_LIST_ALL}"
        resolved = resolve_action(action)
        if resolved is None:
            return f"Unknown action '{action}'.{_unknown_action_hint(action)} {_LIST_ALL}"
        info = ACTIONS[resolved]
        lines = [
            f"## {resolved} (category: {info.category})\n",
            f"**{resolved}**: {info.description}",
        ]
        for p, t in info.params.items():
            doc = info.param_docs.get(p, "")
            if doc:
                lines.append(f"  - {p}: {t} — {doc}")
            else:
                lines.append(f"  - {p}: {t}")
        return "\n".join(lines)

    if category:
        # Same spelling rules and length limit as an action name; an unknown one
        # within the limit is echoed as sent.
        if len(category) > _MAX_NAME_LEN:
            return f"Unknown category {_too_long(category)} {_LIST_ALL}"
        name = _normalize(category)
        retired = _retired_category(name)
        if retired:
            return retired
        actions = {k: v for k, v in ACTIONS.items() if v.category == name}
        if not actions:
            cats = sorted({v.category for v in ACTIONS.values()})
            return f"Unknown category '{category}'. Available: {', '.join(cats)}"
        lines = [f"## {name} ({len(actions)} actions)\n"]
        see_also = _CATEGORY_SEE_ALSO.get(name)
        if see_also:
            target, why = see_also
            lines.append(f"See also: {target} (category: {ACTIONS[target].category}) {why}.\n")
        note = _CATEGORY_NOTES.get(name)
        if note:
            lines.append(note)
        for name, info in sorted(actions.items()):
            lines.append(f"**{name}**: {info.description}")
            for p, t in info.params.items():
                doc = info.param_docs.get(p, "")
                if doc:
                    lines.append(f"  - {p}: {t} — {doc}")
                else:
                    lines.append(f"  - {p}: {t}")
            lines.append("")
        return "\n".join(lines)

    by_cat: dict[str, list[str]] = {}
    for name, info in ACTIONS.items():
        by_cat.setdefault(info.category, []).append(name)

    lines = [f"# Available Actions ({len(ACTIONS)} total)\n"]
    for cat, names in sorted(by_cat.items()):
        lines.append(f"**{cat}** ({len(names)}): {', '.join(sorted(names))}")
    lines.append(
        '\nUse params={"action": "<name>"} for one action\'s parameters, '
        'or params={"category": "<name>"} for a whole category.'
    )
    return "\n".join(lines)
