"""Every writer of memory entries is on this list, with how it meets ADR-0051.

A surface that builds its own dated file name, or appends an entry, for the
``project_shared`` tier would bring back the day file that two branches cannot
merge, in a repository that opted out of day files. So the functions that do either are
found in the source and compared with the registry below, both ways: a new one
fails until it is classified, and a row whose function stopped doing it fails
until it is removed.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import memtomem

SRC = Path(memtomem.__file__).parent

#: Can write to project_shared: takes its default name from the one helper, and
#: the author and the refusals from ``shared_entry.write_layout``.
SHARED = "shared"
#: Its base is ``require_user_base``, which refuses a project tier.
USER_ONLY = "user-only"
#: Defines a name or writes what a listed surface composed.
PLUMBING = "plumbing"

ENTRY_WRITERS = {
    "cli/agent_cmd.py::_run_share": USER_ONLY,
    "cli/memory.py::_add": SHARED,
    "cli/review_cmd.py::_decide": USER_ONLY,
    "cli/shell.py::_cmd_add": USER_ONLY,
    "integrations/langgraph.py::add": SHARED,
    "memory_scope.py::consolidation_file_name": PLUMBING,
    "memory_scope.py::day_file_name": PLUMBING,
    "memory_scope.py::decode_day_file_namespace": PLUMBING,
    "memory_scope.py::default_write_file_name": PLUMBING,
    "memory_scope.py::share_copy_file_name": PLUMBING,
    "memory_scope.py::successor": PLUMBING,
    # Names its own unique file and hands it to ``_mem_add_core``.
    "server/tools/consolidation.py::_consolidate_apply_held": PLUMBING,
    "server/tools/memory_crud.py::_append_entries": PLUMBING,
    "server/tools/memory_crud.py::_save_batch_entry": PLUMBING,
    "server/tools/memory_crud.py::_mem_add_core": SHARED,
    "server/tools/memory_crud.py::_write_layout": PLUMBING,
    "server/tools/memory_crud.py::mem_batch_add": SHARED,
    "server/tools/multi_agent.py::mem_agent_share": PLUMBING,
    "shared_entry.py::target": PLUMBING,
    "tools/day_files.py::_create": PLUMBING,
    "tools/day_files.py::plan_day_file": PLUMBING,
    "tools/entry_replacement.py::_create": PLUMBING,
    "tools/memory_writer.py::append_entry": PLUMBING,
    "web/routes/scratch.py::promote_scratch": USER_ONLY,
    "web/routes/system_indexing.py::add_memory": SHARED,
}

#: What each function that rewrites a memory file in place must also use.
REWRITERS = {
    "server/tools/memory_crud.py::mem_edit": "entry_replacement",
    "server/tools/memory_crud.py::_delete_chunk": "entry_replacement",
    "web/routes/chunks.py::edit_chunk": "entry_replacement",
    "web/routes/chunks.py::delete_chunk": "entry_replacement",
    # Moves the header of entries written before entry files existed, on request.
    "tools/header_migration.py::rewrite_entry_headers": None,
    "tools/day_files.py::split_day_file": None,
    "tools/entry_replacement.py::retire_old": None,
    "tools/memory_writer.py::replace_chunk_body": None,
    "tools/memory_writer.py::replace_lines": None,
    "tools/memory_writer.py::remove_lines": None,
    "tools/memory_writer.py::rewrite_whole_file": None,
}

NAMERS = {
    "day_file_name",
    "default_write_file_name",
    "share_copy_file_name",
    "consolidation_file_name",
    "write_layout",
    "_write_layout",
}
APPENDERS = {"append_entry", "append_blocks", "format_entry_block"}
IN_PLACE = {
    "replace_chunk_body",
    "replace_lines",
    "remove_lines",
    "rewrite_whole_file",
    "_rewrite_in_place",
}


def _names(node: ast.AST) -> set[str]:
    """Every name and attribute read below ``node``, a function passed as a value included."""
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)
    }


def _builds_a_dated_markdown_name(node: ast.AST) -> bool:
    """An f-string ending in ``.md`` that holds a date, however it is spelled."""
    if not isinstance(node, ast.JoinedStr) or not node.values:
        return False
    last = node.values[-1]
    if not (isinstance(last, ast.Constant) and str(last.value).endswith(".md")):
        return False
    held = {n.lower() for v in node.values if isinstance(v, ast.FormattedValue) for n in _names(v)}
    return any(
        word in name
        for name in held
        for word in ("date", "day", "today", "strftime", "isoformat", "now", "stamp")
    )


def _functions(source: str):
    """``(name, own nodes, whole function)``: a nested function's nodes are its own only."""
    tree = ast.parse(source)
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef)
    for fn in (n for n in ast.walk(tree) if isinstance(n, kinds)):
        own: list[ast.AST] = []
        todo = list(fn.body)
        while todo:
            node = todo.pop()
            if isinstance(node, (*kinds, ast.ClassDef)):
                continue
            own.append(node)
            todo.extend(ast.iter_child_nodes(node))
        yield fn.name, own, fn


def _writers(source: str) -> set[str]:
    found = set()
    for name, own, _fn in _functions(source):
        read = {n.id for n in own if isinstance(n, ast.Name)} | {
            n.attr for n in own if isinstance(n, ast.Attribute)
        }
        if read & (NAMERS | APPENDERS) or any(map(_builds_a_dated_markdown_name, own)):
            found.add(name)
    return found


def _rewriters(source: str) -> set[str]:
    return {
        name
        for name, own, _fn in _functions(source)
        if {n.id for n in own if isinstance(n, ast.Name)} & IN_PLACE
    }


def _scan(find) -> set[str]:
    return {
        f"{path.relative_to(SRC).as_posix()}::{name}"
        for path in SRC.rglob("*.py")
        for name in find(path.read_text(encoding="utf-8"))
    }


def _function(key: str) -> ast.AST:
    path, name = key.split("::")
    (fn,) = [
        fn for n, _own, fn in _functions((SRC / path).read_text(encoding="utf-8")) if n == name
    ]
    return fn


def test_every_writer_of_entries_is_classified():
    assert _scan(_writers) == set(ENTRY_WRITERS)


def test_every_in_place_rewriter_is_classified():
    assert _scan(_rewriters) == set(REWRITERS)


@pytest.mark.parametrize("key", [k for k, kind in ENTRY_WRITERS.items() if kind == SHARED])
def test_a_shared_surface_uses_the_one_name_and_the_shared_rules(key):
    fn = _function(key)
    names = _names(fn)
    assert names & {"write_layout", "_write_layout"}
    assert {"target", "entry_files", "recheck"} <= names or "_day_file_retarget" in names
    assert "day_file_name" not in names
    assert not any(map(_builds_a_dated_markdown_name, ast.walk(fn)))


@pytest.mark.parametrize("key", [k for k, kind in ENTRY_WRITERS.items() if kind == USER_ONLY])
def test_a_user_only_surface_takes_its_base_from_the_refusing_helper(key):
    names = _names(_function(key))
    assert "require_user_base" in names
    assert "allow_project_tier" not in names


@pytest.mark.parametrize("key", [k for k, used in REWRITERS.items() if used])
def test_a_rewriting_surface_asks_whether_the_tier_keeps_entry_files(key):
    assert REWRITERS[key] in _names(_function(key))


@pytest.mark.parametrize(
    "source",
    [
        "def new(date_str):\n    return f'{date_str}.md'",
        "def new():\n    return f'{datetime.now():%Y-%m-%d}.md'",
        "def new(base, today):\n    return base / f'notes/{today}--x.md'",
        "def new(ns):\n    return day_file_name(ns, 'default', date_str='x')",
        "async def new(t, c):\n    await to_thread(writer.append_entry, t, c)",
    ],
)
def test_the_scan_sees_a_new_surface(source):
    assert _writers(source) == {"new"}


def test_the_scan_passes_over_other_markdown_names():
    assert _writers("def f(name):\n    return f'{name}.md'") == set()
