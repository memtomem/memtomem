"""The memory-dirs routes while the environment sets the list, or a root is protected (#4451).

Both routes edit the list in use and save it. While a variable supplies that list,
the save would replace the user's own list in ``config.json``. These tests use a real
``config.json`` under a temporary home, because what is left in the file is the point.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.config import rejected_sections
from memtomem.config_signature import _build_config
from memtomem.models import IndexingStats
from memtomem.storage import sqlite_helpers
from memtomem.web import hot_reload as _hot_reload
from memtomem.web.app import create_app

from .helpers import set_home, write_new_revision

FIELD_VAR = "MEMTOMEM_INDEXING__MEMORY_DIRS"
SECTION_VAR = "MEMTOMEM_INDEXING"
SECTION_LABEL = f'{SECTION_VAR} (its "memory_dirs" key)'


class _Site:
    """A home with ``mine`` saved in ``config.json``, and an app that uses it."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.config_path = home / ".memtomem" / "config.json"
        self.config_path.parent.mkdir()
        for name in ("mine", "from-env", "more"):
            (home / name).mkdir()
        self.app = create_app(lifespan=None, mode="dev")
        self.app.state.csrf_enforce = False

    def dirs(self, *names: str) -> list[str]:
        return [str(self.home / name) for name in names]

    def save(self, **indexing: list[str]) -> bytes:
        indexing.setdefault("memory_dirs", self.dirs("mine"))
        data = {"indexing": {"auto_discover": False, **indexing}}
        write_new_revision(self.config_path, json.dumps(data))
        return self.config_path.read_bytes()

    def start(self) -> None:
        """Load what is on disk and in the environment, with working components.

        The mocks return usable values, so a route that is not refused gets to the
        effects :meth:`assert_untouched` looks for.
        """
        state = self.app.state
        state.config = _hot_reload._build_fresh_config()
        state.config_signature = _hot_reload.current_signature()
        state.last_reload_error = None
        state.storage = AsyncMock()
        state.storage.transaction = MagicMock(side_effect=lambda **_: contextlib.nullcontext())
        state.storage.get_source_files_with_counts = AsyncMock(
            return_value=[(self.home / "more" / "note.md", 1)]
        )
        state.storage.delete_by_source = AsyncMock(return_value=1)
        state.search_pipeline = AsyncMock()
        state.search_pipeline.invalidate_cache = MagicMock()
        state.index_engine = AsyncMock()
        state.index_engine.index_path = AsyncMock(return_value=IndexingStats(1, 1, 1, 0, 0, 1.0))
        state.embedder = AsyncMock()
        state.dedup_scanner = AsyncMock()
        state.file_watcher = AsyncMock()

    def in_use(self) -> list[str]:
        # As text: ``Path`` equality ignores letter case on Windows.
        return [str(p) for p in self.app.state.config.indexing.memory_dirs]

    def saved(self) -> dict:
        return json.loads(self.config_path.read_text(encoding="utf-8"))["indexing"]

    def assert_untouched(self) -> None:
        state = self.app.state
        state.index_engine.index_path.assert_not_called()
        state.storage.transaction.assert_not_called()
        state.storage.delete_by_source.assert_not_called()
        state.file_watcher.reconfigure.assert_not_called()


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Site:
    set_home(monkeypatch, tmp_path)
    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_"):
            monkeypatch.delenv(name, raising=False)
    return _Site(tmp_path)


@pytest.fixture
async def client(site: _Site):
    transport = ASGITransport(app=site.app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _request(client: AsyncClient, route: str, path: str | Path):
    body: dict[str, object] = {"path": str(path)}
    if route == "remove":
        body["delete_chunks"] = True
    return client.post(f"/api/memory-dirs/{route}", json=body)


def _as_reported(name: str) -> str:
    """Windows keeps the names of environment variables in upper case."""
    return name.upper() if os.name == "nt" else name


# -- the environment sets the list ------------------------------------------------


@pytest.mark.parametrize("route", ["add", "remove"])
@pytest.mark.parametrize(
    ("names", "labels"),
    [
        ([FIELD_VAR], [FIELD_VAR]),
        ([FIELD_VAR.lower()], [_as_reported(FIELD_VAR.lower())]),
        ([SECTION_VAR], [SECTION_LABEL]),
        ([FIELD_VAR, SECTION_VAR], [FIELD_VAR, SECTION_LABEL]),
    ],
    ids=["field", "lower-case", "section", "both"],
)
async def test_an_edit_is_refused_while_a_variable_sets_the_list(
    site, client, monkeypatch, route, names, labels
) -> None:
    before = site.save()
    # ``more`` is listed for the remove and new for the add.
    listed = site.dirs("from-env", "more") if route == "remove" else site.dirs("from-env")
    for name in names:
        is_section = name == SECTION_VAR
        value = {"memory_dirs": listed + site.dirs("section-only")} if is_section else listed
        monkeypatch.setenv(name, json.dumps(value))
    site.start()
    in_use = site.in_use()
    assert site.dirs("from-env")[0] in in_use, "the variable has to be in effect"

    response = await _request(client, route, site.home / "more")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    for label in labels:
        assert label in detail
    assert "from-env" not in detail and "section-only" not in detail
    assert site.config_path.read_bytes() == before
    assert site.in_use() == in_use
    site.assert_untouched()


async def test_a_refused_add_creates_no_directory(site, client, monkeypatch) -> None:
    site.save()
    monkeypatch.setenv(FIELD_VAR, json.dumps(site.dirs("from-env")))
    site.start()

    response = await _request(client, "add", site.home / "new" / "deep")

    assert response.status_code == 409, response.text
    assert not (site.home / "new").exists()


async def test_adding_a_directory_the_variable_lists_is_refused_too(
    site, client, monkeypatch
) -> None:
    site.save()
    monkeypatch.setenv(FIELD_VAR, json.dumps(site.dirs("from-env")))
    site.start()

    response = await _request(client, "add", site.home / "from-env")

    assert response.status_code == 409, response.text
    assert FIELD_VAR in response.json()["detail"]
    site.assert_untouched()


@pytest.mark.parametrize("route", ["add", "remove"])
async def test_the_variable_is_checked_before_the_path_and_the_reload(
    site, client, monkeypatch, route
) -> None:
    site.save()
    monkeypatch.setenv(FIELD_VAR, json.dumps(site.dirs("from-env")))
    site.start()

    with patch.object(_hot_reload, "reload_if_stale", AsyncMock()) as reload:
        response = await _request(client, route, "bad\x00path")

    assert response.status_code == 409, response.text
    assert FIELD_VAR in response.json()["detail"]
    reload.assert_not_called()


async def test_a_section_variable_without_the_list_does_not_refuse(
    site, client, monkeypatch
) -> None:
    site.save()
    monkeypatch.setenv(SECTION_VAR, json.dumps({"max_chunk_tokens": 700}))
    site.start()

    added = await _request(client, "add", site.home / "more")
    assert added.status_code == 200, added.text
    assert added.json()["index_status"] == "success"
    assert len(site.saved()["memory_dirs"]) == 2

    removed = await _request(client, "remove", (site.home / "more").resolve())
    assert removed.status_code == 200, removed.text
    assert removed.json()["deleted_chunks"] == 1
    assert len(site.saved()["memory_dirs"]) == 1


async def test_the_saved_lists_load_again_once_the_variable_is_gone(
    site, client, monkeypatch
) -> None:
    """The add used to save ``vault`` as writable beside its protection."""
    before = site.save(read_only_memory_dirs=site.dirs("vault"))
    (site.home / "vault").mkdir()
    monkeypatch.setenv(FIELD_VAR, json.dumps(site.dirs("from-env")))
    site.start()

    response = await _request(client, "add", site.home / "vault")

    assert response.status_code == 409, response.text
    assert FIELD_VAR in response.json()["detail"]
    assert site.config_path.read_bytes() == before
    monkeypatch.delenv(FIELD_VAR)
    fresh = _hot_reload._build_fresh_config(migrate=False)
    assert [str(p) for p in fresh.indexing.memory_dirs] == site.dirs("mine")
    assert [str(p) for p in fresh.indexing.read_only_memory_dirs] == site.dirs("vault")


# -- the directory overlaps a protected one ----------------------------------------


async def _assert_overlap_refused(site: _Site, client: AsyncClient, path: Path) -> None:
    before = site.config_path.read_bytes()
    in_use = site.in_use()
    existed = path.exists()

    response = await _request(client, "add", path)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "read_only_memory_dirs" in detail
    assert str(site.app.state.config.indexing.read_only_memory_dirs[0]) in detail
    assert site.config_path.read_bytes() == before
    assert site.in_use() == in_use
    assert path.exists() == existed
    site.assert_untouched()


@pytest.mark.parametrize("candidate", ["area/vault", "area/vault/inner", "area"])
@pytest.mark.parametrize("vault_exists", [True, False])
async def test_adding_an_overlap_with_a_protected_directory_is_refused(
    site, client, candidate, vault_exists
) -> None:
    if vault_exists:
        (site.home / "area" / "vault").mkdir(parents=True)
    site.save(read_only_memory_dirs=site.dirs("area/vault"))
    site.start()

    await _assert_overlap_refused(site, client, site.home / candidate)


@pytest.mark.requires_symlinks
async def test_an_overlap_through_a_linked_parent_is_refused(site, client) -> None:
    (site.home / "area" / "vault").mkdir(parents=True)
    (site.home / "alias").symlink_to(site.home / "area", target_is_directory=True)
    site.save(read_only_memory_dirs=site.dirs("area/vault"))
    site.start()

    await _assert_overlap_refused(site, client, site.home / "alias" / "vault" / "inner")


@pytest.mark.requires_symlinks
async def test_a_listed_directory_that_now_leads_into_a_protected_one_is_refused(
    site, client
) -> None:
    """The lists were disjoint when they were loaded; a relinked parent changed that."""
    (site.home / "vault").mkdir()
    site.save(
        memory_dirs=site.dirs("mine", "parent/notes"), read_only_memory_dirs=site.dirs("vault")
    )
    site.start()
    (site.home / "parent").symlink_to(site.home / "vault", target_is_directory=True)

    await _assert_overlap_refused(site, client, site.home / "parent" / "notes")


@pytest.mark.parametrize("candidate", ["area/vault", "area/vault/new", "AREA"])
async def test_an_overlap_under_another_case_is_refused(site, client, candidate) -> None:
    """``resolve()`` keeps the case it was given, so the spellings alone look disjoint."""
    (site.home / "area" / "Vault").mkdir(parents=True)
    if not (site.home / "area" / "vAULT").exists():
        pytest.skip("filesystem is case-sensitive; the alias is a different directory")
    site.save(read_only_memory_dirs=site.dirs("area/Vault"))
    site.start()

    await _assert_overlap_refused(site, client, site.home / candidate)


async def test_an_overlap_with_an_unresolvable_protected_directory_is_refused(
    site, client, monkeypatch
) -> None:
    """The next load compares its spelling then, and refuses the two lists (#4524)."""
    vault = (site.home / "area" / "vault").resolve()
    site.save(read_only_memory_dirs=[str(vault)])
    site.start()
    real = sqlite_helpers.resolve_path

    def resolve(path: Path) -> Path:
        if path == vault:
            raise OSError("cannot resolve")
        return real(path)

    monkeypatch.setattr(sqlite_helpers, "resolve_path", resolve)

    await _assert_overlap_refused(site, client, site.home / "area")


@pytest.mark.parametrize("candidate", ["AREA/vault", "AREA/vault/new"])
async def test_a_missing_protected_directory_under_another_case_is_refused(
    site, client, candidate
) -> None:
    """Only the parent exists, so the protected directory has no identity to compare."""
    (site.home / "area").mkdir()
    if not (site.home / "AREA").exists():
        pytest.skip("filesystem is case-sensitive; the alias is a different directory")
    site.save(read_only_memory_dirs=site.dirs("area/vault"))
    site.start()

    await _assert_overlap_refused(site, client, site.home / candidate)
    assert not (site.home / "area" / "vault").exists()


async def test_protection_saved_after_the_start_is_seen(site, client) -> None:
    site.save()
    site.start()
    site.save(read_only_memory_dirs=site.dirs("vault"))
    before = site.config_path.read_bytes()

    response = await _request(client, "add", site.home / "vault")

    assert response.status_code == 409, response.text
    assert "read_only_memory_dirs" in response.json()["detail"]
    assert site.config_path.read_bytes() == before
    assert not (site.home / "vault").exists()
    site.app.state.index_engine.index_path.assert_not_called()


# -- a variable hides the protected list (#4479) -------------------------------------

PROTECTED_VAR = "MEMTOMEM_INDEXING__READ_ONLY_MEMORY_DIRS"


def _fragment(site: _Site, name: str, **indexing: list[str]) -> None:
    folder = site.config_path.parent / "config.d"
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(json.dumps({"indexing": indexing}), encoding="utf-8")


def _load_without(monkeypatch: pytest.MonkeyPatch, *names: str):
    for name in names:
        monkeypatch.delenv(name)
    return _hot_reload._build_fresh_config().indexing


@pytest.mark.parametrize("candidate", ["area/vault", "area/vault/inner", "area"])
@pytest.mark.parametrize("layer", ["config.json", "config.d"])
@pytest.mark.parametrize(
    "variables",
    [
        {PROTECTED_VAR: "[]"},
        {SECTION_VAR: '{"Read_Only_Memory_Dirs": []}'},
        {PROTECTED_VAR: "[]", SECTION_VAR: '{"read_only_memory_dirs": []}'},
    ],
    ids=["field", "section", "both"],
)
async def test_an_overlap_with_a_hidden_protected_directory_is_refused(
    site, client, monkeypatch, variables, layer, candidate
) -> None:
    vault = site.dirs("area/vault")
    if layer == "config.json":
        site.save(read_only_memory_dirs=vault)
    else:
        site.save()
        _fragment(site, "10.json", read_only_memory_dirs=vault)
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    site.start()
    assert site.app.state.config.indexing.read_only_memory_dirs == []
    before = site.config_path.read_bytes()

    response = await _request(client, "add", site.home / candidate)

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    # Whole names: one variable's name starts with the other's.
    assert f"once {' and '.join(variables)} no longer replaces" in detail
    assert site.config_path.read_bytes() == before
    assert not (site.home / "area").exists()
    site.assert_untouched()
    assert len(_load_without(monkeypatch, *variables).read_only_memory_dirs) == 1


async def test_a_disjoint_add_loads_again_once_the_variable_is_gone(
    site, client, monkeypatch
) -> None:
    site.save(read_only_memory_dirs=site.dirs("vault"))
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    site.start()

    response = await _request(client, "add", site.home / "more")

    assert response.status_code == 200, response.text
    indexing = _load_without(monkeypatch, PROTECTED_VAR)
    assert [p.name for p in indexing.memory_dirs] == ["mine", "more"]
    assert [p.name for p in indexing.read_only_memory_dirs] == ["vault"]


async def test_the_list_in_use_still_protects_beside_a_different_saved_one(
    site, client, monkeypatch
) -> None:
    site.save(read_only_memory_dirs=site.dirs("saved-vault"))
    monkeypatch.setenv(PROTECTED_VAR, json.dumps(site.dirs("env-vault")))
    site.start()

    for name in ("env-vault", "saved-vault"):
        response = await _request(client, "add", site.home / name)
        assert response.status_code == 409, response.text
        assert name in response.json()["detail"]
        assert not (site.home / name).exists()
    site.assert_untouched()


def _hide_a_conflict_in_the_list_in_use(site: _Site, monkeypatch: pytest.MonkeyPatch) -> bytes:
    """``vault`` is in use as a memory directory only while the variable is set.

    Without it the loader ignores the fragment that adds ``vault``.
    """
    vault = site.dirs("vault")
    _fragment(site, "10.json", read_only_memory_dirs=vault)
    _fragment(site, "20.json", memory_dirs=vault)
    data = {"indexing": {"auto_discover": False, "read_only_memory_dirs": vault}}
    write_new_revision(site.config_path, json.dumps(data))
    _hot_reload._build_fresh_config()  # loads as it is
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    site.start()
    assert "vault" in [Path(p).name for p in site.in_use()]
    return site.config_path.read_bytes()


async def test_an_add_does_not_save_another_directory_that_is_protected(
    site, client, monkeypatch
) -> None:
    """The save writes the whole list in use, so ``vault`` would go with ``new``."""
    before = _hide_a_conflict_in_the_list_in_use(site, monkeypatch)

    response = await _request(client, "add", site.home / "new")

    assert response.status_code == 409, response.text
    assert "vault" in response.json()["detail"]
    assert site.config_path.read_bytes() == before
    assert not (site.home / "new").exists()
    site.assert_untouched()
    _load_without(monkeypatch, PROTECTED_VAR)


async def test_a_listed_directory_is_accepted_when_nothing_is_saved(
    site, client, monkeypatch
) -> None:
    before = _hide_a_conflict_in_the_list_in_use(site, monkeypatch)
    listed = next(p for p in site.in_use() if Path(p).name != "vault")

    response = await _request(client, "add", listed)

    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Already in memory_dirs"
    assert site.config_path.read_bytes() == before


def _hide_a_removable_conflict_in_the_list_in_use(
    site: _Site,
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, str] | None = None,
) -> bytes:
    """``vault`` and ``extra`` are in use while the variable hides ``read_only_memory_dirs``.

    Without the variable the loader ignores ``20.json`` because ``vault``
    overlaps the saved protected list.
    """
    (site.home / "vault").mkdir(exist_ok=True)
    (site.home / "extra").mkdir(exist_ok=True)
    vault = site.dirs("vault")
    _fragment(site, "10.json", read_only_memory_dirs=vault)
    _fragment(site, "20.json", memory_dirs=site.dirs("vault", "extra"))
    data = {"indexing": {"auto_discover": False, "read_only_memory_dirs": vault}}
    write_new_revision(site.config_path, json.dumps(data))
    _hot_reload._build_fresh_config()  # loads as it is
    for name, value in (variables or {PROTECTED_VAR: "[]"}).items():
        monkeypatch.setenv(name, value)
    site.start()
    names = [Path(p).name for p in site.in_use()]
    assert names == ["memories", "vault", "extra"]
    return site.config_path.read_bytes()


@pytest.mark.parametrize(
    "variables",
    [
        {PROTECTED_VAR: "[]"},
        {SECTION_VAR: '{"Read_Only_Memory_Dirs": []}'},
        {PROTECTED_VAR: "[]", SECTION_VAR: '{"read_only_memory_dirs": []}'},
    ],
    ids=["field", "section", "both"],
)
async def test_a_remove_that_would_save_another_protected_directory_is_refused(
    site, client, monkeypatch, variables
) -> None:
    """Removing ``extra`` would persist ``vault`` beside its hidden protection (#4509)."""
    before = _hide_a_removable_conflict_in_the_list_in_use(site, monkeypatch, variables)
    in_use = site.in_use()

    response = await _request(client, "remove", (site.home / "extra").resolve())

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "vault" in detail
    assert f"once {' and '.join(variables)} no longer replaces" in detail
    assert site.config_path.read_bytes() == before
    assert site.in_use() == in_use
    site.assert_untouched()
    indexing = _load_without(monkeypatch, *variables)
    assert [p.name for p in indexing.read_only_memory_dirs] == ["vault"]


async def test_removing_the_overlapping_directory_itself_succeeds(
    site, client, monkeypatch
) -> None:
    """Removing ``vault`` itself leaves only ``extra`` and loads once the env var is unset."""
    _hide_a_removable_conflict_in_the_list_in_use(site, monkeypatch)

    response = await _request(client, "remove", (site.home / "vault").resolve())

    assert response.status_code == 200, response.text
    indexing = _load_without(monkeypatch, PROTECTED_VAR)
    assert [p.name for p in indexing.memory_dirs] == ["memories", "extra"]
    assert [p.name for p in indexing.read_only_memory_dirs] == ["vault"]


async def test_a_disjoint_remove_loads_again_once_the_variable_is_gone(
    site, client, monkeypatch
) -> None:
    site.save(memory_dirs=site.dirs("mine", "more"), read_only_memory_dirs=site.dirs("vault"))
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    site.start()

    response = await _request(client, "remove", (site.home / "more").resolve())

    assert response.status_code == 200, response.text
    indexing = _load_without(monkeypatch, PROTECTED_VAR)
    assert [p.name for p in indexing.memory_dirs] == ["mine"]
    assert [p.name for p in indexing.read_only_memory_dirs] == ["vault"]


async def test_a_remove_is_refused_when_the_saved_protection_cannot_be_read(
    site, client, monkeypatch, caplog
) -> None:
    vault = site.dirs("vault\x1b[2J")
    before = site.save(
        memory_dirs=vault + site.dirs("more"),
        read_only_memory_dirs=vault,
    )
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    site.start()

    response = await _request(client, "remove", (site.home / "more").resolve())

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "could not be read" in detail and PROTECTED_VAR in detail
    assert str(site.home) not in detail
    logged = [r.getMessage() for r in caplog.records if "saved protection" in r.getMessage()]
    assert len(logged) == 1
    assert "\\x1b[2J" in logged[0] and "\x1b" not in logged[0]
    assert site.config_path.read_bytes() == before
    site.assert_untouched()


async def test_a_project_conflict_under_its_own_variable_does_not_refuse(
    site, client, monkeypatch
) -> None:
    vault = site.dirs("vault")
    site.save(read_only_memory_dirs=vault, project_memory_dirs=vault)
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    monkeypatch.setenv("MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS", "[]")
    site.start()

    response = await _request(client, "add", site.home / "more")

    assert response.status_code == 200, response.text


async def test_a_rejected_section_elsewhere_does_not_refuse_a_disjoint_add(
    site, client, monkeypatch
) -> None:
    """A start ignores such a section, and so does an add when no variable is set."""
    site.save(read_only_memory_dirs=site.dirs("vault"))
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    site.start()
    data = json.loads(site.config_path.read_text(encoding="utf-8"))
    data["embedding"] = {
        "provider": "onnx",
        "model": "intfloat/multilingual-e5-small",
        "dimension": 1024,
    }
    write_new_revision(site.config_path, json.dumps(data))
    site.app.state.config = _build_config(quiet=True, validate_profile=False)
    assert "embedding" in rejected_sections(site.app.state.config)
    site.app.state.config_signature = _hot_reload.current_signature()

    refused = await _request(client, "add", site.home / "vault")
    accepted = await _request(client, "add", site.home / "more")

    assert refused.status_code == 409, refused.text
    assert "vault, which the saved read_only_memory_dirs" in refused.json()["detail"]
    assert accepted.status_code == 200, accepted.text
    assert len(site.saved()["memory_dirs"]) == 2


async def test_an_add_is_refused_when_the_saved_protection_cannot_be_read(
    site, client, monkeypatch, caplog
) -> None:
    vault = site.dirs("vault\x1b[2J")
    before = site.save(memory_dirs=vault, read_only_memory_dirs=vault)
    monkeypatch.setenv(PROTECTED_VAR, "[]")
    site.start()

    response = await _request(client, "add", site.home / "new")

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "could not be read" in detail and PROTECTED_VAR in detail
    assert str(site.home) not in detail
    logged = [r.getMessage() for r in caplog.records if "saved protection" in r.getMessage()]
    assert len(logged) == 1
    assert "\\x1b[2J" in logged[0] and "\x1b" not in logged[0]
    assert site.config_path.read_bytes() == before
    assert not (site.home / "new").exists()
    site.assert_untouched()


# -- when the directory is created -------------------------------------------------


async def test_a_new_directory_beside_a_protected_one_is_created_and_added(site, client) -> None:
    """``vault2`` shares only the spelling of its first letters with ``vault``."""
    site.save(read_only_memory_dirs=site.dirs("vault"))
    site.start()

    response = await _request(client, "add", site.home / "vault2")

    assert response.status_code == 200, response.text
    assert response.json()["index_status"] == "success"
    assert (site.home / "vault2").is_dir()
    assert len(site.saved()["memory_dirs"]) == 2


async def test_a_listed_directory_that_is_missing_is_created(site, client) -> None:
    site.save(memory_dirs=site.dirs("mine", "gone"))
    site.start()

    response = await _request(client, "add", site.home / "gone")

    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Already in memory_dirs"
    assert (site.home / "gone").is_dir()


async def test_an_add_refused_for_a_broken_file_creates_no_directory(site, client) -> None:
    site.save()
    site.start()
    write_new_revision(site.config_path, "{broken")

    response = await _request(client, "add", site.home / "new")

    assert response.status_code == 409, response.text
    assert "Config file invalid on disk" in response.json()["detail"]
    assert not (site.home / "new").exists()
