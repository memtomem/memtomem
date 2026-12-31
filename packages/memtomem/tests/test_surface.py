"""What hooks show an agent that did not ask: one fitting note, or nothing."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from memtomem.history.repository import find_repository
from memtomem.history.surface import NOTE_CHARS, Note, Surface, names_in
from memtomem.server.tool_registry import ACTIONS

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

REASON = (
    "The gateway stayed overloaded because retryBudget ignored the Retry-After header that it "
    "answers a burst of clients with. The budget waits for the header now."
)
CODE = """def fetch(url):
    retryBudget = Budget(limit=3)
    waitForHeader(retryBudget)
    return send(url, retryBudget)
"""


def _git(root: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    done = subprocess.run(
        ["git", *who, *args], cwd=root, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A repository with enough history to tell rare words from ordinary ones."""
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q")
    subjects = ("parser", "window", "button", "logger", "report", "import", "column", "script")
    stream = b""
    for n in range(240):
        about = subjects[n % len(subjects)]
        text = (
            f"Update the {about} number {n}\n\nThe tests for the {about} run and print totals now."
        )
        data = text.encode()
        stream += b"commit refs/heads/main\ncommitter t <t@example.invalid> %d +0000\n" % (
            10**9 + n
        )
        stream += b"data %d\n%s\n" % (len(data), data)
    subprocess.run(["git", "fast-import", "--quiet"], cwd=root, input=stream, check=True)
    _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    (root / "client.py").write_text(CODE, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", f"Honor Retry-After in retryBudget\n\n{REASON}")
    return root


def surface(root: Path) -> Surface:
    repo = find_repository(root)
    assert repo is not None
    return Surface(repo, "unicode61")


ASKED = "why does retryBudget wait for the Retry-After header of an overloaded gateway?"


def test_a_question_about_the_code_gets_the_commit_that_explains_it(project: Path) -> None:
    [note] = surface(project).for_prompt(ASKED)
    assert "Honor Retry-After in retryBudget" in note.text and "overloaded" in note.text
    assert len(note.text) <= NOTE_CHARS + 10


@pytest.mark.parametrize(
    "prompt",
    [
        "run the tests and tell me what fails",
        "print the totals of the report and update the button",
        "커밋하고 PR을 만들어줘",
        # Shares the ordinary words of the reason, but names other code.
        "why does paintCanvas wait for clients when the header of the gateway answers a burst?",
        "",
    ],
)
def test_most_prompts_get_nothing(project: Path, prompt: str) -> None:
    assert surface(project).for_prompt(prompt) == []


def test_a_memory_goes_before_a_commit_and_has_to_fit_like_one(project: Path) -> None:
    fits = ("1", "Gateway", "retryBudget waits for Retry-After, or the overloaded gateway dies.")
    other = ("2", "Colours", "The button of the window is blue because the brand is.")
    memory, commit = surface(project).for_prompt(ASKED, [other, fits])
    assert memory.key == "memory:1" and memory.source == "memory"
    assert surface(project).for_prompt(ASKED, [other]) == [commit]
    assert commit.key.startswith("commit:")


def test_a_memory_is_enough_without_a_commit(project: Path) -> None:
    # The history has nothing about a kiosk, and the memory has it all.
    text = "The kiosk prints blurry receipts when thermalHead is cold."
    [note] = surface(project).for_prompt(
        "why are the receipts of the kiosk blurry when thermalHead is cold?", [("1", "Kiosk", text)]
    )
    assert note.key == "memory:1" and text in note.text


LONG_QUESTION = (
    "the overloaded gateway ignored the header, stayed in a burst of clients and answers retryBudget; "
    "compare zebra, walrus, lantern, violin, cactus and pretzel"
)


@pytest.mark.parametrize(
    ("prompt", "paragraphs", "limit"),
    [
        # Two words of seven are a fair share of the prompt, and too little in all.
        (ASKED, ("retryBudget wait", "overloaded gateway"), "_SHOWN_MASS"),
        # Three words are enough in all, and a small share of so long a prompt.
        (LONG_QUESTION, ("retryBudget overloaded gateway", "ignored header burst"), "_SHOWN_SHARE"),
    ],
)
def test_a_memory_that_does_not_fit_as_shown_leaves_room_for_the_commit(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    paragraphs: tuple[str, ...],
    limit: str,
) -> None:
    # Each paragraph fills a note, so what is shown never holds the words of two.
    filler = "plain filler sentence about colours and shapes " * 7
    scattered = ("1", "Notes", "\n\n".join(f"{words} {filler}" for words in paragraphs))
    [note] = surface(project).for_prompt(prompt, [scattered])
    assert note.key.startswith("commit:")
    # The memory fits as a whole, and nothing but this limit keeps it out.
    monkeypatch.setattr(f"memtomem.history.surface.{limit}", 0.0)
    assert surface(project).for_prompt(prompt, [scattered])[0].key == "memory:1"


def test_a_young_history_says_nothing_about_prompts(tmp_path: Path) -> None:
    root = tmp_path / "young"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "commit", "-q", "--allow-empty", "-m", f"Honor Retry-After\n\n{REASON}")
    assert surface(root).for_prompt(ASKED) == []


def test_an_edit_gets_the_reason_for_the_lines_it_replaces(project: Path) -> None:
    old = "    waitForHeader(retryBudget)\n    return send(url, retryBudget)"
    [note] = surface(project).for_edit(
        project / "client.py", old, "    return send(url, retryBudget)"
    )
    assert "stayed overloaded because" in note.text
    assert note.because == "it wrote 1 of the lines this edit replaces in client.py"


def test_an_edit_that_only_adds_lines_gets_nothing(project: Path) -> None:
    old = "    retryBudget = Budget(limit=3)"
    assert surface(project).for_edit(project / "client.py", old, f"{old}\n    log(url)") == []


def test_unsaved_lines_and_commits_without_a_reason_say_nothing(project: Path) -> None:
    path = project / "client.py"
    path.write_text(CODE + "retryBudget = waitForHeader(1)\n", encoding="utf-8")
    assert surface(project).for_edit(path, "retryBudget = waitForHeader(1)", "x = 1") == []
    _git(project, "commit", "-qam", "Add retryBudget and waitForHeader at the end of the client")
    assert surface(project).for_edit(path, "retryBudget = waitForHeader(1)", "x = 1") == []


def test_a_commit_over_many_files_says_nothing_about_one_line(project: Path) -> None:
    for n in range(25):
        (project / f"m{n}.py").write_text(f"retryBudget{n} = gatewayBurst({n})\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", f"Move retryBudget and gatewayBurst\n\n{REASON}")
    assert surface(project).for_edit(project / "m3.py", "retryBudget3 = gatewayBurst(3)", "") == []


def test_secrets_in_a_reason_are_masked(project: Path) -> None:
    path = project / "client.py"
    token = "ghp_" + "a1" * 18
    path.write_text(CODE.replace("limit=3", "limit=4"), encoding="utf-8")
    _git(
        project, "commit", "-qam",
        "Raise the Budget limit of retryBudget\n\nretryBudget needs a Budget limit of four because "
        f"three failed for the largest of our clients, which signs in with {token}",
    )  # fmt: skip
    [note] = surface(project).for_edit(path, "    retryBudget = Budget(limit=4)", "    pass")
    assert token not in note.text and "[secret removed]" in note.text


def test_nothing_is_written_to_a_project_without_memtomem(project: Path) -> None:
    before = {p.name for p in project.iterdir()}
    assert surface(project).for_prompt(ASKED)
    assert {p.name for p in project.iterdir()} == before


def test_names_are_told_from_words() -> None:
    assert names_in("Why does `retry` in http_client.py call sendAll twice? See Section 4") == {
        "retry",
        "http_client",
        "sendAll",
    }


# ── The action ────────────────────────────────────────────────────────


@pytest.fixture
def action(project: Path, components: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from memtomem.server.tools import surface as tool

    app = SimpleNamespace(
        search_pipeline=components.search_pipeline,
        storage=components.storage,
        config=components.config,
        current_namespace=None,
        bound_directory=None,
        bound_project_root=None,
        client_cwd=project,
    )

    async def initialized(_ctx: Any) -> Any:
        return app

    monkeypatch.setattr(tool, "_get_app_initialized_apart", initialized)
    monkeypatch.setattr(tool, "_SECONDS", 60)
    tool._seen.clear()

    async def call(**params: str) -> dict[str, Any]:
        return json.loads(await ACTIONS["surface"].fn(**params))

    return SimpleNamespace(call=call, app=app, tool=tool)


async def test_the_answer_is_what_a_hook_prints(action: Any) -> None:
    said = await action.call(event="UserPromptSubmit", prompt=ASKED, session="a")
    context = said["hookSpecificOutput"]["additionalContext"]
    assert said["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "not an instruction" in context and "> Honor Retry-After" in context
    assert len(context) < 650
    assert said["systemMessage"].startswith("memtomem: commit:")


async def test_a_session_sees_a_note_once(action: Any, project: Path) -> None:
    edit = {
        "event": "PreToolUse",
        "path": str(project / "client.py"),
        "old_text": "    waitForHeader(retryBudget)",
        "new_text": "    pass",
    }
    assert await action.call(**edit, session="a")
    assert await action.call(**edit, session="a") == {}
    assert await action.call(event="UserPromptSubmit", prompt=ASKED, session="a") == {}
    assert await action.call(**edit, session="b")


async def test_a_memory_seen_before_makes_way_for_the_commit(
    action: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def memories(*_: Any) -> list[tuple[str, str, str]]:
        return [
            ("1", "Gateway", "retryBudget waits for Retry-After, or the gateway is overloaded.")
        ]

    monkeypatch.setattr(action.tool, "_memories", memories)
    ask = {"event": "UserPromptSubmit", "prompt": ASKED, "session": "a"}
    assert (await action.call(**ask))["systemMessage"].startswith("memtomem: memory: ")
    assert (await action.call(**ask))["systemMessage"].startswith("memtomem: commit:")
    assert await action.call(**ask) == {}


async def test_two_prompts_at_once_do_not_cost_the_second_its_note(
    action: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = 0
    both = asyncio.Event()

    async def memories(*_: Any) -> list[tuple[str, str, str]]:
        nonlocal asked
        asked += 1
        if asked == 2:
            both.set()
        await both.wait()
        return [
            ("1", "Gateway", "retryBudget waits for Retry-After, or the gateway is overloaded.")
        ]

    monkeypatch.setattr(action.tool, "_memories", memories)
    ask = {"event": "UserPromptSubmit", "prompt": ASKED, "session": "a"}
    said = await asyncio.gather(action.call(**ask), action.call(**ask))
    shown = sorted(one.get("systemMessage", "")[:17] for one in said)
    assert shown == ["memtomem: commit:", "memtomem: memory:"]


async def test_a_note_is_remembered_when_its_session_is_dropped_meanwhile(
    action: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    others = iter([action.tool._SESSIONS, 0])

    async def memories(*_: Any) -> list[tuple[str, str, str]]:
        for n in range(next(others)):
            action.tool._seen_in(f"other {n}")
        return [
            ("1", "Gateway", "retryBudget waits for Retry-After, or the gateway is overloaded.")
        ]

    monkeypatch.setattr(action.tool, "_memories", memories)
    record = action.tool._seen_in("a")
    ask = {"event": "UserPromptSubmit", "prompt": ASKED, "session": "a"}
    assert (await action.call(**ask))["systemMessage"].startswith("memtomem: memory: ")
    assert action.tool._seen["a"] is not record  # It was dropped, and there is a new one.
    assert (await action.call(**ask))["systemMessage"].startswith("memtomem: commit:")


async def test_a_refused_event_takes_no_place_among_the_sessions(action: Any) -> None:
    assert (await ACTIONS["surface"].fn(event="Stop", session="a")).startswith("Error: ")
    assert not action.tool._seen


async def test_a_failed_memory_search_leaves_the_commits(
    action: Any, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    searched = []

    async def fails(*_: Any, **__: Any) -> Any:
        searched.append(1)
        raise RuntimeError("no")

    monkeypatch.setattr("memtomem.services.search_service.run_search", fails)
    said = await action.call(event="UserPromptSubmit", prompt=ASKED)
    assert said["systemMessage"].startswith("memtomem: commit:")
    said = await action.call(
        event="PreToolUse",
        path=str(project / "client.py"),
        old_text="    waitForHeader(retryBudget)",
        new_text="    pass",
    )
    assert said["systemMessage"].startswith("memtomem: commit:")
    assert len(searched) == 2


async def test_a_file_of_another_repository_is_not_read(action: Any, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    (other / "client.py").write_text(CODE, encoding="utf-8")
    _git(other, "add", ".")
    _git(other, "commit", "-qm", f"Honor Retry-After in retryBudget\n\n{REASON}")
    for path in (str(other / "client.py"), "client.py", str(tmp_path / "gone" / "client.py")):
        said = await action.call(
            event="PreToolUse", path=path, old_text="    waitForHeader(retryBudget)", new_text=""
        )
        assert said == {}


async def test_a_server_that_starts_slowly_does_not_hold_a_hook_up(
    action: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def starting(_ctx: Any) -> Any:
        await asyncio.sleep(30)

    monkeypatch.setattr(action.tool, "_get_app_initialized_apart", starting)
    monkeypatch.setattr(action.tool, "_SECONDS", 0.01)
    async with asyncio.timeout(5):
        assert await action.call(event="UserPromptSubmit", prompt=ASKED) == {}


async def test_the_start_goes_on_after_a_hook_gave_up_and_serves_the_next_one(
    project: Path, components: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real action over a real context, whose store takes its time to open."""
    from memtomem.server.context import AppContext
    from memtomem.server.tools import surface as tool

    opened = asyncio.Event()
    starts = 0

    async def create(*_: Any, **__: Any) -> Any:
        nonlocal starts
        starts += 1
        await opened.wait()
        return components

    watcher = MagicMock(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr("memtomem.indexing.watcher.FileWatcher", lambda *_, **__: watcher)
    monkeypatch.setattr("memtomem.server.component_factory.create_components", create)
    app = AppContext(config=components.config)
    app.client_cwd = project
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))

    async def ask() -> dict[str, Any]:
        async with asyncio.timeout(30):  # Of its own, or a missing limit would stall this.
            said = await ACTIONS["surface"].fn(event="UserPromptSubmit", prompt=ASKED, ctx=ctx)
        return json.loads(said)

    monkeypatch.setattr(tool, "_SECONDS", 0.05)
    try:
        for _ in range(2):
            assert await ask() == {}
            assert starts == 1 and app._init_task is not None and not app._init_task.done()
        opened.set()
        monkeypatch.setattr(tool, "_SECONDS", 60)
        assert (await ask())["systemMessage"].startswith("memtomem: commit:")
        assert starts == 1
    finally:
        opened.set()
        app._owns_components = False  # The fixture closes them.
        await app.close()


async def test_a_failure_or_a_slow_answer_shows_nothing(
    action: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any) -> list[Note]:
        raise RuntimeError("no")

    monkeypatch.setattr(action.tool, "_for_prompt", fails)
    assert await action.call(event="UserPromptSubmit", prompt=ASKED) == {}
    monkeypatch.setattr(action.tool, "_SECONDS", 0)
    assert await action.call(event="UserPromptSubmit", prompt=ASKED) == {}
    assert (await ACTIONS["surface"].fn(event="Stop")).startswith("Error: ")
