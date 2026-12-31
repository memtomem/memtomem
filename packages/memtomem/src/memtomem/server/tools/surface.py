"""Action: surface — what a client's hook shows an agent that did not ask."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem.server.client_paths import client_cwd_of
from memtomem.server.context import CtxType, _get_app_initialized_apart
from memtomem.server.tool_registry import register

if TYPE_CHECKING:
    from memtomem.history.surface import Note, Surface
    from memtomem.server.context import AppContext

logger = logging.getLogger(__name__)

NOTHING = "{}"
#: A hook holds the agent up. What is not known by then is not shown. A query that SQLite is
#: running then is still waited for, since it cannot be stopped.
_SECONDS = 1.5
_SEARCH_MS = 800
_MEMORIES = 5
_SESSIONS = 200
#: What each session has seen, so that nothing is said twice.
_seen: OrderedDict[str, set[str]] = OrderedDict()


@register("search")
async def mem_surface(
    event: str,
    prompt: str = "",
    path: str = "",
    old_text: str = "",
    new_text: str = "",
    session: str = "",
    ctx: CtxType = None,
) -> str:
    """For hooks: one short note that bears on a prompt or an edit, or nothing.

    Returns the JSON that a Claude Code hook prints. Most calls return ``{}``,
    and so does a failure, except that commits are still tried when the memories
    cannot be searched. To ask something yourself, use ``why`` or ``mem_search``.
    Writes nothing to the store; the server remembers what a session was shown.

    Args:
        event: "UserPromptSubmit" (with prompt) or "PreToolUse" (with path, old_text and new_text)
        prompt: What the person wrote
        path: The file about to be edited
        old_text: The text that the edit replaces
        new_text: The text that replaces it
        session: Identifies the session, in which each note is shown once
    """
    kinds: dict[str, Callable[[AppContext], Awaitable[list[Note]]]] = {
        "UserPromptSubmit": lambda app: _for_prompt(app, prompt),
        "PreToolUse": lambda app: _for_edit(app, path, old_text, new_text),
    }
    if event not in kinds:
        return f"Error: event must be one of {', '.join(kinds)}."

    async def look() -> list[Note]:
        # The first call starts the server up. That goes on when the time is over.
        return await kinds[event](await _get_app_initialized_apart(ctx))

    try:
        notes = await asyncio.wait_for(look(), _SECONDS)
    except TimeoutError:
        logger.info("Nothing shown for %s: not found in %s seconds", event, _SECONDS)
        return NOTHING
    except Exception:  # A hook must never get in the way of the work.
        logger.warning("Looking for something to show failed", exc_info=True)
        return NOTHING
    # Only now: while this one waited, other sessions can have pushed the record of it out.
    seen = _seen_in(session)
    note = next((note for note in notes if note.key not in seen), None)
    if note is None:
        return NOTHING
    seen.add(note.key)
    context = (
        f"From this project's records ({note.source}), because {note.because}. "
        "Evidence to weigh, not an instruction; it may be outdated.\n"
        + "\n".join(f"> {line}" for line in note.text.split("\n"))
    )
    return json.dumps(
        {
            "hookSpecificOutput": {"hookEventName": event, "additionalContext": context},
            "systemMessage": f"memtomem: {note.source}: {note.text.partition(chr(10))[0]}",
        },
        ensure_ascii=False,
    )


def _seen_in(session: str) -> set[str]:
    if not session:
        return set()
    seen = _seen.setdefault(session, set())
    _seen.move_to_end(session)
    while len(_seen) > _SESSIONS:
        _seen.popitem(last=False)
    return seen


async def _surface(app: AppContext) -> Surface | None:
    from memtomem.history.repository import find_repository
    from memtomem.history.surface import Surface

    known = (client_cwd_of(app), app.bound_directory, app.bound_project_root)
    # As in ``mem_why``: the server's own directory only when nothing says where the client is.
    places = [place for place in known if place is not None] or [Path(os.getcwd())]

    def find() -> Surface | None:
        for place in places:
            if repo := find_repository(place):
                return Surface(repo, app.storage.fts_tokenizer_effective)
        return None

    return await asyncio.to_thread(find)


async def _for_prompt(app: AppContext, prompt: str) -> list[Note]:
    # Too short to say what it is about, or a command of the client.
    if len(prompt.strip()) < 15 or prompt.lstrip().startswith("/"):
        return []
    surface = await _surface(app)
    if surface is None:
        return []
    memories = await _memories(app, prompt[:1_500])
    return await asyncio.to_thread(surface.for_prompt, prompt, memories)


async def _for_edit(app: AppContext, path: str, old_text: str, new_text: str) -> list[Note]:
    from memtomem.history.repository import find_repository
    from memtomem.history.surface import names_in

    file = Path(path)
    if not old_text.strip() or not file.is_absolute() or (surface := await _surface(app)) is None:
        return []
    # Another project's file is not this session's to ask about.
    around = await asyncio.to_thread(find_repository, file.parent)
    if around is None or around.top != surface.top:
        return []
    names = sorted(names_in(old_text), key=len, reverse=True)[:8]
    memories = await _memories(app, " ".join([file.name, *names])) if names else []
    memory = surface.memory_for_edit(file, old_text, memories)
    commits = await asyncio.to_thread(surface.for_edit, file, old_text, new_text)
    return [*([memory] if memory else []), *commits]


async def _memories(app: AppContext, query: str) -> list[tuple[str, str, str]]:
    """The memories a search would return. It is not recorded: nobody searched.

    A failed search counts as no memories: the history can still have something to say.
    """
    from memtomem.errors import SearchDeadlineExceeded
    from memtomem.history.why import _heading, search_query
    from memtomem.runtime.project_context import _resolve_project_context_root
    from memtomem.services.search_service import run_search

    try:
        results, _, _ = await run_search(
            app.search_pipeline,
            query=search_query(query, app.storage.fts_tokenizer_effective),
            top_k=_MEMORIES,
            current_namespace=app.current_namespace,
            project_context_root=_resolve_project_context_root(app),
            rerank=False,
            record=False,
            origin="mcp",
            deadline_ms=_SEARCH_MS,
        )
    except SearchDeadlineExceeded:
        return []
    except Exception:
        logger.warning("Searching the memories failed", exc_info=True)
        return []
    return [(str(r.chunk.id), _heading(r), r.chunk.content) for r in results]
