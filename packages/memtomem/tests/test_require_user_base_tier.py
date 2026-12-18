"""#2322 — ``require_user_base`` must actually return the *user* tier.

ADR-0011 §5 gives a ``project_shared`` write two gates: Gate A scans the
content, Gate B takes an explicit confirmation and records
``project_shared.confirmed_via=``. A whole family of writers never takes a
destination from the caller — the session-end summary archive, the Notion /
Obsidian importers, ``mem_fetch``, scratch promote, ``mm review approve``,
``mm agent share``, ``mm shell``'s ``add`` — they derive it from
``indexing.memory_dirs[0]``. They therefore have no confirmation argument and
no human to ask, which is exactly why the tier of that base has to be settled
before they write: ``memory_dirs`` and ``project_memory_dirs`` can overlap, and
nothing in config validation forbids it.

The registration check is load-bearing here rather than incidental: the
*default* user directory ``~/.memtomem/memories`` matches the project path
pattern at a positive offset, so a classification that skipped registration
would refuse every default install. That is the
``test_default_user_dir_shaped_like_a_project_path_passes`` pin below.
"""

from __future__ import annotations

import sys
import unicodedata
from pathlib import Path

import pytest

from memtomem.errors import ConfigError
from memtomem.memory_scope import EMPTY_MEMORY_DIRS_ERROR, require_user_base


def _tier(tmp_path, name: str = "memories"):
    """A canonical ``<project>/.memtomem/<name>`` directory."""
    d = tmp_path / "proj" / ".memtomem" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_plain_user_dir_passes(tmp_path):
    base = tmp_path / "memories"
    base.mkdir()
    assert require_user_base([base], []) == base.resolve()


def test_default_user_dir_shaped_like_a_project_path_passes(tmp_path):
    """``~/.memtomem/memories`` matches the project pattern; registration is
    the only thing that separates it from a real project tier.

    If this helper classified with ``project_memory_dirs=None`` — the mode
    that skips the registration check — the *default* install would refuse.
    """
    home_like = _tier(tmp_path)  # <root>/proj/.memtomem/memories
    assert require_user_base([home_like], []) == home_like.resolve()


def test_project_shaped_but_unregistered_passes(tmp_path):
    """Registration governs: an unregistered sibling tier does not make the
    configured base a project tier."""
    base = _tier(tmp_path)
    other = tmp_path / "other" / ".memtomem" / "memories"
    other.mkdir(parents=True)
    assert require_user_base([base], [other]) == base.resolve()


def test_registered_project_shared_base_refuses(tmp_path):
    base = _tier(tmp_path)
    with pytest.raises(ConfigError) as exc:
        require_user_base([base], [base])
    message = str(exc.value)
    # Positive assertions: the operator has to be able to act on this without
    # reading the source. Both config fields, the tier, and the path.
    assert "indexing.memory_dirs[0]" in message
    assert "indexing.project_memory_dirs" in message
    assert "project_shared" in message
    assert str(base.resolve()) in message
    assert "ADR-0011" in message


def test_registered_project_local_base_refuses(tmp_path):
    base = _tier(tmp_path, "memories.local")
    with pytest.raises(ConfigError) as exc:
        require_user_base([base], [base])
    assert "project_local" in str(exc.value)


def test_project_local_refusal_does_not_claim_git_or_gate_b(tmp_path):
    """``project_local`` is gitignored and has no Gate B, so the shared
    tier's rationale is simply false there.

    Told the wrong reason, an operator goes looking for a confirmation flag
    that does not exist on these surfaces or on that tier.
    """
    shared = _tier(tmp_path, "memories")
    local = _tier(tmp_path, "memories.local")

    with pytest.raises(ConfigError) as shared_exc:
        require_user_base([shared], [shared])
    with pytest.raises(ConfigError) as local_exc:
        require_user_base([local], [local])

    shared_msg, local_msg = str(shared_exc.value), str(local_exc.value)

    # The shared tier keeps the git / Gate B rationale …
    assert "git-tracked" in shared_msg
    assert "ADR-0011 §5" in shared_msg
    # … and project_local must not borrow it.
    assert "git-tracked" not in local_msg
    assert "ADR-0011" not in local_msg
    # It states its own reason instead, rather than merely omitting the wrong one.
    assert "a default user-scope read does not see" in local_msg
    # Both still name the way out.
    for msg in (shared_msg, local_msg):
        assert "indexing.project_memory_dirs" in msg


def test_refusal_looks_past_the_first_registered_entry(tmp_path):
    """The overlap does not have to be the first ``project_memory_dirs``
    entry — a scan that only compared index 0 would pass this."""
    base = _tier(tmp_path)
    unrelated = tmp_path / "elsewhere" / ".memtomem" / "memories"
    unrelated.mkdir(parents=True)
    with pytest.raises(ConfigError):
        require_user_base([base], [unrelated, base])


def test_only_the_first_memory_dir_decides(tmp_path):
    """A project tier *later* in ``memory_dirs`` is not the write target, so
    it does not refuse — only ``memory_dirs[0]`` is the derived base."""
    user = tmp_path / "memories"
    user.mkdir()
    proj = _tier(tmp_path)
    assert require_user_base([user, proj], [proj]) == user.resolve()


def test_empty_memory_dirs_still_names_the_config_field(tmp_path):
    """#1768's refusal survives — the new check runs after it, not instead."""
    with pytest.raises(ConfigError) as exc:
        require_user_base([], [])
    assert str(exc.value) == EMPTY_MEMORY_DIRS_ERROR


def test_allow_project_tier_defaults_to_refusing(tmp_path):
    """The escape hatch errs toward protection: omitting it refuses.

    A caller who forgets the flag gets the guard, not a silent bypass —
    the opposite of what a defaulted ``project_memory_dirs`` would have
    done, and the reason this one is safe to have at all.
    """
    base = _tier(tmp_path)
    with pytest.raises(ConfigError):
        require_user_base([base], [base])
    assert require_user_base([base], [base], allow_project_tier=True) == base.resolve()


def test_allow_project_tier_is_keyword_only():
    """Positionally reachable, it would be one argument-order slip from
    disabling the guard at a call site nobody edited."""
    import inspect

    param = inspect.signature(require_user_base).parameters["allow_project_tier"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY


def test_allow_project_tier_still_refuses_an_empty_memory_dirs(tmp_path):
    """It waives the tier check, not the #1768 refusal — there is no base
    to hand back at all."""
    with pytest.raises(ConfigError) as exc:
        require_user_base([], [], allow_project_tier=True)
    assert str(exc.value) == EMPTY_MEMORY_DIRS_ERROR


def test_project_memory_dirs_is_required():
    """Not a defaulted parameter: a caller that omits it fails loudly rather
    than silently opting out of the guard."""
    with pytest.raises(TypeError):
        require_user_base(["/tmp/memories"])  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# #3981 — another case or Unicode form of a registered tier
# ---------------------------------------------------------------------------
#
# ``classify_scope`` compares spellings, and where ``resolve()`` keeps the
# spelling it is given (APFS), an alias of a registered tier classifies as
# ``user``. The identity tests leave both spellings absent: on Windows
# ``resolve()`` reads an existing path back in its on-disk spelling, so the
# classifier, not the ownership check, would answer.

POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="ntpath.expanduser guesses ~user as a sibling of the current profile",
)
UNKNOWN_USER_ROOT = Path("~no_such_user_3981/.memtomem/memories")
NFC_NAME = unicodedata.normalize("NFC", "café")
NFD_NAME = unicodedata.normalize("NFD", "café")


def _absent_alias(tmp_path, leaf: str = "memories") -> tuple[Path, Path]:
    """A registered tier and an alias of it, neither created; only the project exists."""
    (tmp_path / "proj").mkdir()
    registered = tmp_path / "proj" / ".memtomem" / leaf
    alias = tmp_path / "proj" / ".MEMTOMEM" / leaf.upper()
    return registered, alias


def _record_identity(monkeypatch, answer: bool | None) -> list[tuple[Path, Path]]:
    from memtomem import memory_scope

    calls: list[tuple[Path, Path]] = []

    def recorder(a: Path, b: Path) -> bool | None:
        calls.append((a, b))
        return answer

    monkeypatch.setattr(memory_scope, "_same_directory", recorder)
    return calls


def test_an_alias_of_an_absent_registered_tier_refuses(tmp_path):
    """Neither spelling exists, so no filesystem can prove them two directories."""
    registered, alias = _absent_alias(tmp_path)

    with pytest.raises(ConfigError) as exc:
        require_user_base([alias], [registered])

    message = str(exc.value)
    assert "indexing.memory_dirs[0]" in message
    assert str(alias.resolve()) in message
    # Respelling memory_dirs[0] as the tier is registered would only meet #2322's
    # refusal, so the advice the ownership check gives a target is left out.
    assert "Spell the target" not in message
    assert not alias.exists() and not registered.exists()


@pytest.mark.parametrize(
    "alias_parts",
    [("proj", ".MEMTOMEM", "MEMORIES"), ("PROJ", ".memtomem", "memories")],
    ids=["marker-alias", "project-alias"],
)
def test_a_case_alias_of_a_registered_tier_refuses(tmp_path, alias_parts):
    shared = _tier(tmp_path)
    if not (tmp_path / "PROJ" / ".MEMTOMEM").exists():
        pytest.skip("this filesystem distinguishes case, so there is no case alias")

    with pytest.raises(ConfigError) as exc:
        require_user_base([tmp_path.joinpath(*alias_parts)], [shared])
    assert "project_shared" in str(exc.value)


@pytest.mark.parametrize(
    ("leaf", "tier"), [("memories", "project_shared"), ("memories.local", "project_local")]
)
def test_an_alias_proven_the_registered_tier_refuses_as_that_tier(
    tmp_path, monkeypatch, leaf, tier
):
    registered, alias = _absent_alias(tmp_path, leaf)
    calls = _record_identity(monkeypatch, True)

    with pytest.raises(ConfigError) as exc:
        require_user_base([alias], [registered])

    assert calls, "the identity of the two spellings was not asked"
    message = str(exc.value)
    assert f"registered {tier} tier" in message
    assert ("git-tracked" in message) is (tier == "project_shared")


def test_an_alias_proven_another_directory_passes(tmp_path, monkeypatch):
    """What a case-sensitive filesystem answers: two names, two directories."""
    registered, alias = _absent_alias(tmp_path)
    calls = _record_identity(monkeypatch, False)

    assert require_user_base([alias], [registered]) == alias.resolve()
    assert calls, "the identity of the two spellings was not asked"


def test_a_unicode_alias_of_a_registered_tier_refuses(tmp_path):
    shared = tmp_path / NFC_NAME / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    alias = tmp_path / NFD_NAME / ".memtomem" / "memories"
    if not alias.exists():
        pytest.skip("this filesystem distinguishes Unicode normal forms")

    with pytest.raises(ConfigError) as exc:
        require_user_base([alias], [shared])
    assert "project_shared" in str(exc.value)


@POSIX_ONLY
def test_a_base_with_no_tier_marker_does_not_read_the_registry(tmp_path):
    """An unresolvable registration elsewhere must not refuse an ordinary user base."""
    base = tmp_path / "notes"
    base.mkdir()

    assert require_user_base([base], [UNKNOWN_USER_ROOT]) == base.resolve()


@POSIX_ONLY
def test_a_folded_tier_base_with_an_unresolvable_registration_refuses(tmp_path):
    """Which tier the base is cannot be told, so it is refused, without naming the entry."""
    base = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES"

    with pytest.raises(ConfigError) as exc:
        require_user_base([base], [UNKNOWN_USER_ROOT])

    message = str(exc.value)
    assert "indexing.memory_dirs[0]" in message
    assert "no_such_user" not in message


# ---------------------------------------------------------------------------
# #4228 — exact-tier base translates resolution failures and resolves once
# ---------------------------------------------------------------------------


def _unresolvable_registration(tmp_path: Path, monkeypatch, kind: str) -> tuple[Path, str]:
    """Return ``(registered_root, leaked_token)`` that fails with ``kind`` on resolve."""
    import errno

    if kind == "runtime":
        return UNKNOWN_USER_ROOT, "no_such_user"
    reg = tmp_path / "secret_proj" / ".memtomem" / "memories"
    if kind == "loop":
        reg.parent.mkdir(parents=True)
        reg.symlink_to(reg, target_is_directory=True)
        return reg, "secret_proj"
    if kind == "oserror":
        reg.mkdir(parents=True)
        real_resolve = Path.resolve

        def _resolve(self, *args, **kwargs):
            if self == reg:
                raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))
            return real_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", _resolve)
        return reg, "secret_proj"
    raise AssertionError(f"unknown kind: {kind}")


@POSIX_ONLY
@pytest.mark.parametrize("kind", ["runtime", "loop", "oserror"])
def test_exact_tier_base_translates_unresolvable_registration_to_config_error(
    tmp_path, monkeypatch, kind
):
    """An exact-tier base refuses with ``ConfigError`` and leaks no registered path (#4228)."""
    base = tmp_path / "home" / ".memtomem" / "memories"
    registered, leaked_token = _unresolvable_registration(tmp_path, monkeypatch, kind)

    with pytest.raises(ConfigError) as exc:
        require_user_base([base], [registered])

    message = str(exc.value)
    assert "indexing.memory_dirs[0]" in message
    assert "indexing.project_memory_dirs" in message
    assert leaked_token not in message
    assert exc.value.__suppress_context__ or exc.value.__context__ is None


def test_exact_tier_base_resolves_registered_roots_once(tmp_path, monkeypatch):
    """Exact-tier bases share one resolved root list between classify and ownership (#4228)."""
    from memtomem import memory_scope

    base = tmp_path / "home" / ".memtomem" / "memories"
    regs = [
        tmp_path / "proj_a" / ".memtomem" / "memories",
        tmp_path / "proj_b" / ".memtomem" / "memories.local",
    ]
    for d in (base, *regs):
        d.mkdir(parents=True)

    calls: list[Path | str] = []
    real_resolve = memory_scope.resolve_registered_project_dir

    def _recording_resolve(d: Path | str) -> Path:
        calls.append(d)
        return real_resolve(d)

    monkeypatch.setattr(memory_scope, "resolve_registered_project_dir", _recording_resolve)

    assert require_user_base([base], regs) == base.resolve()
    assert calls == regs


@POSIX_ONLY
@pytest.mark.parametrize("kind", ["runtime", "loop", "oserror"])
def test_pinned_store_reads_stay_total_when_exact_tier_base_hits_unresolvable_registration(
    tmp_path, monkeypatch, kind
):
    """``PinnedContextStore`` remembers the ``ConfigError`` so reads work and writes refuse."""
    from memtomem.config import Mem2MemConfig
    from memtomem.pinned import PinnedContextStore

    base = tmp_path / "home" / ".memtomem" / "memories"
    base.mkdir(parents=True)
    registered, leaked_token = _unresolvable_registration(tmp_path, monkeypatch, kind)

    config = Mem2MemConfig()
    config.indexing.memory_dirs = [base]
    config.indexing.project_memory_dirs = [registered]

    store = PinnedContextStore(config)
    assert store.list() == []
    assert store.get("missing") is None
    assert store.search_exclusion_roots() == (base.resolve() / "pinned",)

    with pytest.raises(ConfigError) as set_exc:
        store.set("note", "hello", scope="user")
    assert "indexing.memory_dirs[0]" in str(set_exc.value)
    assert leaked_token not in str(set_exc.value)

    with pytest.raises(ConfigError) as del_exc:
        store.delete("note", scope="user")
    assert "indexing.memory_dirs[0]" in str(del_exc.value)
    assert leaked_token not in str(del_exc.value)
