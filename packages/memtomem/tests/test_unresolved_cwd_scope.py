"""A project-tier scope refuses when the caller's directory cannot be resolved (#4050).

The project-context lookup answers ``None`` for a caller outside every registered
project, and an explicit ``scope="project_shared"`` then reads every project's
rows: the deliberate cross-project search of ADR-0011 section 6. It gave the same
``None`` when the directory could not be resolved at all, such as a server whose
worktree was deleted, so that search ran for a caller nobody had placed outside a
project. Such a read now refuses with
:class:`~memtomem.errors.ProjectContextUnresolved`.

Only reads whose scope reaches a project tier refuse. Without a scope, or with
``scope="user"``, the answer is what it was.

The refusals are regressions. Before the fix they read both projects' rows, except
that a client directory inside project A was judged by its name after it went bad and
read A's, and Python 3.12's loop error reached the caller with its path. The tests
under "Controls" pin what must not change. They read the same rows before the fix,
except an unscoped read from a looping client directory on 3.12, which was that error.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from _subprocess_env import subprocess_env
from helpers import StubCtx
from memtomem.errors import (
    PROJECT_CONTEXT_UNRESOLVED_MESSAGE,
    PROJECT_DIR_UNAVAILABLE_MESSAGE,
    ProjectContextUnresolved,
)
from memtomem.models import ScopeFilter
from memtomem.runtime import project_context
from memtomem.server.context import AppContext
from memtomem.server.tools.ask import mem_ask
from memtomem.server.tools.entity import mem_entity_graph, mem_entity_search
from memtomem.server.tools.project_bind import mem_project_bind
from memtomem.server.tools.recall import mem_recall
from memtomem.server.tools.search import mem_search
from memtomem.server.tools.temporal import mem_timeline

WORD = "zebracrossing"
REFUSAL = f"Error: {PROJECT_CONTEXT_UNRESOLVED_MESSAGE}"
PROJECT_SCOPES = ["project_shared", "project_local", "project_*", "*", "user,project_shared"]
OWNERS = ("ownedbyuser", "ownedbya", "ownedbyb")

POSIX = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX symlink loops, modes, and removal of a cwd in use"
)


def _tier(root: Path) -> Path:
    return root / ".memtomem" / "memories"


def _owners(text: str) -> set[str]:
    """Whose notes a reply shows."""
    return {owner for owner in OWNERS if owner in text}


@pytest.fixture
async def projects(bm25_only_components, tmp_path):
    """Registered projects A and B and the user tier, one note each."""
    comp, mem_dir = bm25_only_components
    base = tmp_path / "projects"
    a, b = base / "A", base / "B"
    notes = {
        "ownedbyuser": mem_dir / "note.md",
        "ownedbya": _tier(a) / "note.md",
        "ownedbyb": _tier(b) / "note.md",
    }
    for root in (a, b):
        _tier(root).mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [_tier(a), _tier(b)]
    for owner, note in notes.items():
        note.write_text(f"## Note\n\n{WORD} {owner}\n", encoding="utf-8")
        await comp.index_engine.index_path(note.parent)
        (chunk,) = await comp.storage.list_chunks_by_source(note)
        await comp.storage.upsert_entities(
            str(chunk.id),
            [
                {"entity_type": "technology", "entity_value": WORD},
                {"entity_type": "person", "entity_value": owner},
            ],
        )
    app = AppContext.from_components(comp)
    return SimpleNamespace(comp=comp, app=app, ctx=StubCtx(app), a=a, b=b, base=base)


@pytest.fixture
def gone(monkeypatch):
    """``os.getcwd`` fails for the lookup, as it does in a deleted directory.

    Only for the lookup: Windows' ``resolve`` calls ``os.getcwd`` for an absolute
    path too, so a failure everywhere would make every healthy path unresolvable.
    """

    def _getcwd():
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr(project_context, "os", SimpleNamespace(getcwd=_getcwd))


def _web_app(comp):
    from memtomem.web.app import create_app
    from memtomem.web.deps import require_configured

    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.dependency_overrides[require_configured] = lambda: None
    return app


async def _web_search(app, **params):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(
            "/api/search", params={k: v for k, v in params.items() if v is not None}
        )


async def _read(surface: str, p, scope: str | None, monkeypatch, capsys) -> str:
    """One read through ``surface``: its text, with a refusal as ``Error: <message>``."""
    if surface == "web":
        resp = await _web_search(_web_app(p.comp), q=WORD, scope=scope)
        if resp.status_code != 200:
            assert resp.status_code == 409, resp.text
            return f"Error: {resp.json()['detail']}"
        return resp.text
    if surface.startswith("mm "):
        from memtomem.cli.memory import _recall
        from memtomem.cli.search import _search

        @asynccontextmanager
        async def components():
            yield p.comp

        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", components)
        capsys.readouterr()
        try:
            if surface == "mm search":
                await _search(WORD, 10, None, None, None, scope, None, "plain")
            else:
                await _recall(None, None, 10, None, None, None, scope, "plain")
        except ProjectContextUnresolved as exc:
            return f"Error: {exc}"
        return capsys.readouterr().out
    calls = {
        "mem_search": lambda: mem_search(query=WORD, scope=scope, ctx=p.ctx),
        "mem_recall": lambda: mem_recall(scope=scope, ctx=p.ctx),
        "mem_ask": lambda: mem_ask(question=WORD, scope=scope, ctx=p.ctx),
        "mem_timeline": lambda: mem_timeline(topic=WORD, scope=scope, ctx=p.ctx),
        "mem_entity_search": lambda: mem_entity_search(value="ownedby", scope=scope, ctx=p.ctx),
        "mem_entity_graph": lambda: mem_entity_graph(entity=WORD, scope=scope, ctx=p.ctx),
    }
    return await calls[surface]()


SURFACES = [
    "mem_search",
    "mem_recall",
    "mem_ask",
    "mem_timeline",
    "mem_entity_search",
    "mem_entity_graph",
    "mm search",
    "mm recall",
    "web",
]


# ---------------------------------------------------------------------------
# Regressions: a project-tier scope refuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface", SURFACES)
async def test_every_scoped_surface_refuses_a_project_tier(
    projects, gone, monkeypatch, capsys, surface
):
    assert await _read(surface, projects, "project_shared", monkeypatch, capsys) == REFUSAL


@pytest.mark.parametrize("scope", PROJECT_SCOPES)
async def test_every_spelling_that_reaches_a_project_tier_refuses(projects, gone, scope):
    assert await mem_search(query=WORD, scope=scope, ctx=projects.ctx) == REFUSAL


def _delete(path: Path) -> None:
    shutil.rmtree(path)


def _loop(path: Path) -> None:
    shutil.rmtree(path)
    path.symlink_to(path, target_is_directory=True)


def _close_parent(path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root passes a directory without search permission")
    path.parent.chmod(0o000)


SPOILERS = [
    _delete,
    pytest.param(_loop, marks=POSIX),
    pytest.param(_close_parent, marks=POSIX),
]


def _spoiled_client(p, tmp_path: Path, request, where: str, spoil) -> None:
    """Connect from a healthy directory, inside A or outside, that then goes bad."""
    parent = (p.a if where == "inside A" else tmp_path) / "work"
    client = parent / "here"
    client.mkdir(parents=True)
    p.app.client_cwd = client.resolve()
    request.addfinalizer(lambda: parent.chmod(0o755))
    spoil(client)


@pytest.mark.parametrize("where", ["inside A", "outside"])
@pytest.mark.parametrize("spoil", SPOILERS)
async def test_a_connection_whose_directory_went_bad_refuses(
    projects, tmp_path, request, where, spoil
):
    """A shared daemon checks a client's directory at connect; it can go bad after."""
    _spoiled_client(projects, tmp_path, request, where, spoil)

    assert await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx) == REFUSAL


async def test_the_312_loop_error_names_no_path(projects, tmp_path, monkeypatch, caplog):
    """3.12's ``resolve`` raises ``RuntimeError`` for a loop, with the path in it."""
    client = tmp_path / "privateclient"
    projects.app.client_cwd = client
    real = Path.resolve

    def _resolve(self, strict=False):
        if self == client:
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _resolve)

    scoped = await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx)
    unscoped = await mem_search(query=WORD, ctx=projects.ctx)

    assert scoped == REFUSAL
    assert _owners(unscoped) == {"ownedbyuser"}, unscoped
    assert "mem_search failed" in caplog.text
    assert "privateclient" not in caplog.text


@pytest.mark.parametrize("argv", [["search", WORD], ["recall"]], ids=lambda a: a[0])
def test_the_cli_commands_present_the_refusal(tmp_path, monkeypatch, gone, argv):
    """Through Click, on every platform; the subprocess test below is POSIX only."""
    from click.testing import CliRunner

    from memtomem.cli import cli

    @asynccontextmanager
    async def components():
        indexing = SimpleNamespace(project_memory_dirs=[_tier(tmp_path / "A")])
        search = SimpleNamespace(system_namespace_prefixes=[])
        yield SimpleNamespace(config=SimpleNamespace(indexing=indexing, search=search))

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", components)
    scoped = [*argv, "--scope", "project_shared", "--format"]

    as_text = CliRunner().invoke(cli, [*scoped, "plain"])
    as_json = CliRunner().invoke(cli, [*scoped, "json"])

    assert (as_text.exit_code, as_text.stdout) == (1, ""), as_text.output
    assert as_text.stderr.strip() == REFUSAL
    assert as_json.exit_code == 1, as_json.output
    assert json.loads(as_json.stdout) == {"error": PROJECT_CONTEXT_UNRESOLVED_MESSAGE}


def _mm(env: dict[str, str], cwd: Path, *args: str, delete_cwd: bool = False):
    """Run ``mm`` in ``cwd``, which the child deletes before it imports memtomem."""
    prelude = "import os; os.rmdir(os.getcwd()); " if delete_cwd else ""
    return subprocess.run(
        [sys.executable, "-c", f"{prelude}from memtomem.cli import cli; cli()", *args],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


@POSIX
def test_mm_in_a_really_deleted_directory(tmp_path):
    home, mem_dir = tmp_path / "home", tmp_path / "mem"
    a, b = tmp_path / "A", tmp_path / "B"
    dirs = {"ownedbyuser": mem_dir, "ownedbya": _tier(a), "ownedbyb": _tier(b)}
    (home / ".memtomem").mkdir(parents=True)
    for owner, directory in dirs.items():
        directory.mkdir(parents=True)
        (directory / "note.md").write_text(f"## Note\n\n{WORD} {owner}\n", encoding="utf-8")
    config = {
        "embedding": {"provider": "none", "model": "", "dimension": 0},
        "storage": {"sqlite_path": str(tmp_path / "store.db")},
        "indexing": {
            "memory_dirs": [str(mem_dir)],
            "project_memory_dirs": [str(_tier(a)), str(_tier(b))],
        },
    }
    (home / ".memtomem" / "config.json").write_text(json.dumps(config), encoding="utf-8")
    base = {k: v for k, v in os.environ.items() if not k.upper().startswith("MEMTOMEM_")}
    env = subprocess_env(base, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
    for directory in dirs.values():
        indexed = _mm(env, tmp_path, "index", str(directory))
        assert indexed.returncode == 0, indexed.stderr

    def run(*args: str):
        cwd = tmp_path / "gone"
        cwd.mkdir()
        result = _mm(env, cwd, *args, delete_cwd=True)
        assert not cwd.exists()
        return result

    unscoped = run("search", WORD, "--format", "plain")
    assert unscoped.returncode == 0, unscoped.stderr
    assert _owners(unscoped.stdout) == {"ownedbyuser"}, unscoped.stdout

    for args in (("search", WORD), ("recall",)):
        text = run(*args, "--scope", "project_shared", "--format", "plain")
        assert _owners(text.stdout) == set(), text.stdout
        assert text.returncode == 1, text.stderr
        assert text.stderr.strip() == REFUSAL

        as_json = run(*args, "--scope", "project_shared", "--format", "json")
        assert as_json.returncode == 1, as_json.stderr
        assert json.loads(as_json.stdout) == {"error": PROJECT_CONTEXT_UNRESOLVED_MESSAGE}


# ---------------------------------------------------------------------------
# Controls: what stays as it was
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scope", [None, "user"])
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_user_tier_read_is_still_answered(
    projects, gone, monkeypatch, capsys, surface, scope
):
    out = await _read(surface, projects, scope, monkeypatch, capsys)

    assert _owners(out) == {"ownedbyuser"}, out


async def test_a_healthy_directory_outside_every_project_still_searches_all(
    projects, tmp_path, monkeypatch
):
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    out = await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx)

    assert _owners(out) == {"ownedbya", "ownedbyb"}, out


async def test_a_healthy_directory_inside_a_project_still_reads_that_project(projects, monkeypatch):
    monkeypatch.chdir(projects.a)

    out = await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx)

    assert _owners(out) == {"ownedbya"}, out


async def test_without_registered_projects_the_directory_does_not_matter(projects, gone):
    """No directory could be inside a registered project, so ``None`` is a judgement."""
    projects.comp.config.indexing.project_memory_dirs = []

    out = await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx)

    assert _owners(out) == {"ownedbya", "ownedbyb"}, out


@pytest.mark.parametrize("where", ["inside A", "outside"])
@pytest.mark.parametrize("spoil", SPOILERS)
async def test_an_unscoped_read_still_judges_a_bad_client_directory_by_its_name(
    projects, tmp_path, request, where, spoil
):
    _spoiled_client(projects, tmp_path, request, where, spoil)

    out = await mem_search(query=WORD, ctx=projects.ctx)

    # 3.12 raises for a loop instead of returning its spelling. That was an
    # internal error naming the path; now no project is returned.
    unnamed = where == "outside" or (spoil is _loop and sys.version_info < (3, 13))
    assert _owners(out) == ({"ownedbyuser"} if unnamed else {"ownedbyuser", "ownedbya"}), out


@POSIX
async def test_a_looping_registration_is_reported_before_the_directory(projects, tmp_path, gone):
    """Both are wrong; the registrations are judged first (#3987)."""
    loop = _tier(tmp_path / "L")
    loop.parent.mkdir(parents=True)
    loop.symlink_to(loop, target_is_directory=True)
    projects.comp.config.indexing.project_memory_dirs.append(loop)

    out = await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx)

    assert out == f"Error: {PROJECT_DIR_UNAVAILABLE_MESSAGE}"


async def test_a_server_whose_directory_is_gone_can_bind_a_project(projects, gone, monkeypatch):
    """The remedy the message names works in the state that shows it."""
    from memtomem.server.tools import project_bind as bind_mod

    monkeypatch.setattr(bind_mod, "_get_server_transport", lambda: "stdio")

    bound = await mem_project_bind(project_root=str(projects.a), ctx=projects.ctx)
    out = await mem_search(query=WORD, scope="project_shared", ctx=projects.ctx)

    assert bound.startswith("Bound project root:"), bound
    assert _owners(out) == {"ownedbya"}, out


@pytest.mark.parametrize(
    ("scope", "reaches"),
    [
        ("user", False),
        ("user*", False),
        ("nosuchtier", False),
        ("project_shared", True),
        ("project_local", True),
        ("project_*", True),
        ("PROJECT_*", True),
        ("*", True),
        ("user,project_local", True),
        ([], False),
    ],
)
def test_which_filters_reach_a_project_tier(scope, reaches):
    parsed = ScopeFilter.parse(scope)
    assert parsed is not None
    assert parsed.reaches_project_tier() is reaches


# ---------------------------------------------------------------------------
# The web route resolves the context after it validates the scope
# ---------------------------------------------------------------------------


@POSIX
async def test_a_bad_web_request_is_reported_before_a_looping_registration(projects, tmp_path):
    """The order the MCP tools and the CLI have: the caller's mistake comes first."""
    loop = tmp_path / "L" / ".memtomem" / "memories"
    loop.parent.mkdir(parents=True)
    loop.symlink_to(loop, target_is_directory=True)
    projects.comp.config.indexing.project_memory_dirs = [loop]
    app = _web_app(projects.comp)

    malformed = await _web_search(app, q=WORD, scope="nosuchtier")
    no_axis = await _web_search(app, scope="project_shared")
    valid = await _web_search(app, q=WORD)

    assert malformed.status_code == 422, malformed.text
    assert no_axis.status_code == 400, no_axis.text
    assert valid.status_code == 409, valid.text
    assert valid.json() == {"detail": PROJECT_DIR_UNAVAILABLE_MESSAGE}


async def test_a_web_search_without_a_config_is_still_unavailable(projects):
    app = _web_app(projects.comp)
    del app.state.config

    resp = await _web_search(app, q=WORD, scope="nosuchtier")

    assert resp.status_code == 503, resp.text


async def test_the_web_lookup_runs_off_the_event_loop(projects, monkeypatch):
    """It stats every registered directory, and one of them can be a stalled mount."""
    from memtomem.web.routes import search as route

    threads = []

    def lookup(dirs, *, scope=None):
        threads.append(threading.get_ident())

    monkeypatch.setattr(route, "_resolve_project_context_from_dirs", lookup)

    resp = await _web_search(_web_app(projects.comp), q=WORD)

    assert resp.status_code == 200, resp.text
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()
