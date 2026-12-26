"""Architectural guard: every C0 holder is classified, and the skills ones recover.

ADR-0030 §6 gives every first-party canonical artifact one name-keyed lock —
C0, ``<root>/.{name}.lock`` — and §10 adds a second rule on top of it: a writer
that holds C0 over a *skills* canonical must run the recovery prelude
(:func:`memtomem.context.skills.run_swap_prelude`) FIRST, so an interrupted
directory swap is resolved before anything reads or writes that tree.

The prelude's own call sites are not the same set as "every first-party
canonical-skill writer" — PR-G4a-3b found ten holders that took C0 and never
recovered, each a concrete data-loss path (a crash state plus a create/install
materializes a destination, after which recovery reads a different row and
deletes the original). This guard exists so an eleventh cannot arrive quietly.

**Why a guard and not a list.** The design note's hand-written census of gap
sites was written by surface (web CRUD, install, transfer, seeder) and missed
:func:`memtomem.context.skills.copy_skill`, a library entry point that does not
sit on any of those axes. Deriving scope from an enumeration and then guarding
with that same enumeration certifies itself (#1866). So discovery here measures
the tree, and :data:`C0_SITES` must be a SUPERSET of the known table — never
the other way round.

Discovery covers **two acquisition forms**, and neither alone is enough:

1. Approved wrappers (:data:`_WRAPPERS`) — matched as *references*, not just as
   call callees, because a wrapper handed to an executor
   (``asyncio.to_thread(versioning_op_locked, …)``) is a real acquisition that
   a Call-only scan walks straight past. That is the same lesson
   ``test_context_atomic_write_guard`` records for ``.write_text``.
2. Raw derived primitives — ``_file_lock`` / ``async_file_lock`` whose path
   argument derives from ``_lock_path_for`` / ``canonical_lock_path``, however
   indirected (nested call, intermediate variable, comprehension). Matching
   only the literal nested form misses the multi-destination push, which builds
   the path set into a variable first; matching *every* raw ``_file_lock``
   sweeps in unrelated domains (memory CRUD, config, projects).

Every discovered site carries a classification and a written justification;
anything unclassified fails the build.
"""

from __future__ import annotations

import ast
import functools
import pathlib
import re
from dataclasses import dataclass

import pytest

_PACKAGES = pathlib.Path(__file__).resolve().parents[2]
# Keep core registry keys relative to memtomem; adapter keys include langchain_memtomem/.
_SCAN_ROOTS = (_PACKAGES / "memtomem/src/memtomem", _PACKAGES / "langchain-memtomem/src")

#: The four approved C0 wrappers (``context/_canonical_txn.py``). A reference to
#: one of these IS an acquisition — including a bare reference passed to an
#: executor.
_WRAPPERS = frozenset(
    {
        "canonical_sidecar_lock",
        "canonical_lock_shared_budget",
        "acquire_canonical_locks",
        "versioning_op_locked",
    }
)

#: The raw lock primitives. Only an acquisition when the path argument derives
#: from a canonical-lock path builder (below).
_PRIMITIVES = frozenset({"_file_lock", "async_file_lock", "async_noncreating_file_lock"})

#: Memory-file (L2) wrappers that build their OWN key from a DATA path.
#:
#: They need a discovery form of their own. :data:`_PRIMITIVES` (Form 2) only
#: fires when the first argument derives from a lock-path builder, which is
#: exactly what these forbid — so a primitive registration would make every
#: compliant call site invisible. :data:`_WRAPPERS` (Form 1) fires, but records
#: the ``ast.Name``, and the MEMORY_L2 rule reads ``site.node.args[0]``.
#: Form 3 below records the enclosing ``ast.Call`` when there is one and still
#: records a bare reference, which the rule then reports rather than assumes
#: compliant.
#:
#: ``async_detached_source_lock`` and ``async_existing_memory_file_lock`` are
#: the pair taken for a source outside every managed directory (the lock-order
#: block in ``context/_atomic.py``). Both name their lock from the data path.
_DATA_PATH_WRAPPERS = frozenset(
    {
        "async_memory_file_lock",
        "async_writable_memory_file_lock",
        "writable_memory_file_lock",
        "async_detached_source_lock",
        "async_existing_memory_file_lock",
    }
)

#: Single-file writers use the combined helper. Only indexing and namespace
#: operations may choose an existing-only adjacent lock. Migration takes
#: its runtime locks in a separate sorted pass before all writable sidecars.
_COORDINATORS = {"context/_atomic.py", "indexing/engine.py", "services/namespace_management.py"}
_LOCK_PHASE_USERS = {
    "async_detached_source_lock": _COORDINATORS | {"cli/context_cmd.py"},
    "async_existing_memory_file_lock": _COORDINATORS,
    "async_noncreating_file_lock": _COORDINATORS,
}

#: Container methods that carry a lock path into the container they mutate.
_CONTAINER_MUTATORS = frozenset({"add", "append", "extend", "update"})

#: Builders whose result is a canonical (or canonical-shaped) sidecar path.
#: ``settings_lock_paths`` returns the ``_lock_path_for`` sidecars of a settings
#: write's configured paths and their symlink destinations (#3023); without it
#: here the settings writers' acquisitions would drop out of discovery.
_LOCK_PATH_BUILDERS = frozenset(
    {"_lock_path_for", "canonical_lock_path", "memory_lock_path", "settings_lock_paths"}
)

#: Names that satisfy §10 when they dominate a C0 body.
_PRELUDES = frozenset({"run_swap_prelude", "_recover_and_reap_internal_dirs"})

#: Calls allowed to run BEFORE the prelude in the ``lock_loop`` dominance mode.
#:
#: An allowlist, not a blocklist of mutators. A blocklist is not a dominance
#: check at all (Codex code gate): anything it forgets — an unlisted write, or
#: a ``dst.exists()`` probe, which is the very read §10 is about — sails past
#: it. These names are the lock-acquisition machinery and pure computation over
#: paths; nothing here touches an artifact tree, so a body that reaches the
#: prelude having called only these has read and written nothing.
_PRE_PRELUDE_ALLOWED = frozenset(
    {
        # lock acquisition itself
        "_file_lock",
        "async_file_lock",
        "_lock_path_for",
        "canonical_lock_path",
        "memory_lock_path",
        "enter_context",
        "ExitStack",
        "_lock_timeout",
        # pure builtins / path algebra over names
        "sorted",
        "set",
        "frozenset",
        "list",
        "dict",
        "tuple",
        "len",
        "str",
        "append",
        "add",
        "get",
        "keys",
        "values",
        "items",
        "SkillSyncResult",
    }
)

#: Additionally allowed before the prelude in the ``consent_first`` mode: the
#: host-write gate itself and the read-only probes that compute what it
#: discloses. Still no mutator, and still nothing that writes a tree.
_CONSENT_FIRST_ALLOWED = _PRE_PRELUDE_ALLOWED | {
    "host_write_gate",
    "has_pending_swap",
    "exists",
    "is_dir",
    "is_file",
    "target_dir",
    "extend",
    "_canonical_skill_dir",
    "reject_project_local_write",
}

# Classifications.
RUNS_SWAP_PRELUDE = "RUNS_SWAP_PRELUDE"  # C0 over a skills-capable root
EXEMPT = "EXEMPT"  # C0, but never over skills
NON_C0 = "NON_C0"  # a sidecar lock that is not a canonical NAME lock
MEMORY_L2 = "MEMORY_L2"  # the memory-FILE sidecar domain (L2), not context artifacts
INFRASTRUCTURE = "INFRASTRUCTURE"  # the lock-composition helpers themselves

_CLASSIFICATIONS = frozenset({RUNS_SWAP_PRELUDE, EXEMPT, NON_C0, MEMORY_L2, INFRASTRUCTURE})


@dataclass(frozen=True)
class _Site:
    """One discovered acquisition.

    ``key`` is ``(module, qualname, occurrence, callee)`` — deliberately not a
    line number (churns on every unrelated edit) and deliberately not the callee
    alone (``context/migrate.py::_acquire_pair_lock`` takes ``_file_lock`` more
    than once, and a callee-only key would collapse those into one registry
    row).
    """

    module: str
    qualname: str
    occurrence: int
    callee: str
    lineno: int
    node: ast.AST

    @property
    def key(self) -> tuple[str, str, int, str]:
        return (self.module, self.qualname, self.occurrence, self.callee)


def _scan_files() -> list[tuple[str, pathlib.Path]]:
    """Registry key and path for every production module in the core and adapter.

    Narrowing to ``context/**`` + the gateway surfaces would make the guard's
    own scope a hand-written list, which is the failure mode it exists to
    prevent: a C0 lock taken in a new domain would simply not be seen.
    """
    return sorted(
        (path.relative_to(root).as_posix(), path)
        for root in _SCAN_ROOTS
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _qualname_index(tree: ast.AST) -> list[tuple[int, int, str]]:
    """``(start, end, qualname)`` for every function/class body, outermost first."""
    spans: list[tuple[int, int, str]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                spans.append((child.lineno, getattr(child, "end_lineno", child.lineno), name))
                walk(child, f"{name}.")
            else:
                walk(child, prefix)

    walk(tree, "")
    return spans


def _qualname_for(spans: list[tuple[int, int, str]], lineno: int) -> str:
    best = "<module>"
    best_start = -1
    for start, end, name in spans:
        if start <= lineno <= end and start > best_start:
            best, best_start = name, start
    return best


def _alias_expand(
    tree: ast.AST,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    """``local spelling → canonical name`` for wrappers, primitives, builders
    and the data-path wrappers.

    ``import X as Y`` is the one rename an AST scan cannot see through by
    default, and it is a rename the tree is free to adopt tomorrow. Every local
    binding maps back to the original name so classifications keep their keys.
    """
    maps = (
        {n: n for n in _WRAPPERS},
        {n: n for n in _PRIMITIVES},
        {n: n for n in _LOCK_PATH_BUILDERS},
        {n: n for n in _DATA_PATH_WRAPPERS},
    )
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for alias in node.names:
            if alias.asname is None:
                continue
            original = alias.name.rsplit(".", 1)[-1]
            for table in maps:
                if original in table:
                    table[alias.asname] = original
    return maps


def _bound_names(target: ast.AST) -> set[str]:
    return {sub.id for sub in ast.walk(target) if isinstance(sub, ast.Name)}


def _canonical_path_vars(fn: ast.AST, builders: frozenset[str] = _LOCK_PATH_BUILDERS) -> set[str]:
    """Names in *fn* that carry a canonical-lock path, transitively.

    Four binding shapes, and every one of them appears in the tree today:

    * ``lock = _lock_path_for(dst)`` — assignment;
    * ``for lock_path in sorted({_lock_path_for(d) for d in …})`` — the loop
      variable of the multi-destination push and both settings copiers, which
      is the shape gate R8 called out: an intra-statement match sees only the
      comprehension, never the ``_file_lock(lock_path)`` two lines down;
    * ``[…for p in {_lock_path_for(x)}]`` — comprehension generators;
    * ``ordered = sorted([lock_a, lock_b])`` — one hop removed, so the analysis
      iterates to a fixed point rather than looking one level deep;
    * ``paths.add(_lock_path_for(x))`` — a container filled by MUTATION binds
      no name, so an Assign/For-only analysis never taints ``paths`` and the
      ``for p in sorted(paths)`` loop below it stays clean. That blind spot
      hid the ``mm context memory-migrate`` batch acquire
      (``cli/context_cmd.py``) from this guard entirely — a real memory-file
      L2 site, unclassified and unchecked, found while fixing #2130.

    All five rules run inside ONE fixed point, not in sequence: tainting the
    container has to feed the loop-variable rule, and that only happens if
    both are re-evaluated together until nothing grows.
    """
    names: set[str] = set()
    while True:
        known = builders | names
        grown = set(names)
        for node in ast.walk(fn):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                value = node.value
                if value is None or not _mentions(value, known):
                    continue
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    grown |= _bound_names(target)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                if _mentions(node.iter, known):
                    grown |= _bound_names(node.target)
            elif isinstance(node, ast.comprehension):
                if _mentions(node.iter, known):
                    grown |= _bound_names(node.target)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _CONTAINER_MUTATORS
                and isinstance(node.func.value, ast.Name)
                and any(_mentions(arg, known) for arg in node.args)
            ):
                grown.add(node.func.value.id)
        if grown == names:
            return names
        names = grown


def _mentions(node: ast.AST, names: frozenset[str] | set[str]) -> bool:
    """Whether *node*'s subtree references any of *names*."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in names:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in names:
            return True
    return False


def _callee_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def sites_in_source(source: str, module: str) -> tuple[list[_Site], ast.AST]:
    """Discover acquisitions in one module's *source*.

    Split out from the package walk so the guard's own detection can be
    exercised on synthetic modules — a guard that is only ever run against a
    tree it already passes on proves nothing about what it would catch
    (``feedback_pin_test_mutation_validation``).
    """
    tree = ast.parse(source)
    spans = _qualname_index(tree)
    # Local spellings of the tracked names, so a renaming import cannot hide an
    # acquisition: ``from … import canonical_sidecar_lock as c0_lock`` binds a
    # different Name, and a purely name-based scan would see nothing (Codex code
    # gate). The alias is registered under the ORIGINAL name so the registry key
    # stays stable if the alias is later changed.
    wrappers, primitives, builders, data_wrappers = _alias_expand(tree)
    # Form 3 records the Call, so the Name that is its ``.func`` must not also
    # be recorded as a bare reference — one acquisition, one site.
    data_wrapper_callee_nodes = {
        id(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _callee_name(node.func) in data_wrappers
    }
    # Function-scoped variable analysis for the derived-primitive form.
    fn_nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    var_cache = {id(n): _canonical_path_vars(n, frozenset(builders)) for n in fn_nodes}

    def vars_at(lineno: int) -> set[str]:
        found: set[str] = set()
        for fn in fn_nodes:
            if fn.lineno <= lineno <= getattr(fn, "end_lineno", fn.lineno):
                found |= var_cache[id(fn)]
        return found

    hits: list[tuple[int, str, ast.AST]] = []
    for node in ast.walk(tree):
        # Form 1 — a reference to an approved wrapper. The wrappers' own
        # definitions are not matched (a ``def`` is a FunctionDef, not a Name)
        # and neither are imports (an alias) or docstring mentions (a string).
        if isinstance(node, ast.Name) and node.id in wrappers:
            hits.append((node.lineno, wrappers[node.id], node))
            continue
        if isinstance(node, ast.Attribute) and node.attr in wrappers:
            hits.append((node.lineno, wrappers[node.attr], node))
            continue
        # Form 3 — a data-path wrapper. Recorded on the CALL where there is
        # one, so the rule below can read the argument it was handed; a bare
        # reference (handed to an executor, the Form-1 lesson) is still
        # recorded and the rule reports it for want of a visible argument.
        if isinstance(node, ast.Call) and _callee_name(node.func) in data_wrappers:
            hits.append((node.lineno, data_wrappers[_callee_name(node.func)], node))
            continue
        if (
            isinstance(node, (ast.Name, ast.Attribute))
            and (node.id if isinstance(node, ast.Name) else node.attr) in data_wrappers
            and id(node) not in data_wrapper_callee_nodes
        ):
            spelling = node.id if isinstance(node, ast.Name) else node.attr
            hits.append((node.lineno, data_wrappers[spelling], node))
            continue
        # Form 2 — a raw primitive whose path argument is canonical-derived.
        if isinstance(node, ast.Call):
            callee = _callee_name(node.func)
            if callee in primitives and node.args:
                arg = node.args[0]
                if _mentions(arg, set(builders)) or _mentions(arg, vars_at(node.lineno)):
                    hits.append((node.lineno, primitives[callee], node))

    sites: list[_Site] = []
    counters: dict[tuple[str, str], int] = {}
    for lineno, callee, node in sorted(hits, key=lambda t: t[0]):
        qual = _qualname_for(spans, lineno)
        idx = counters.get((qual, callee), 0)
        counters[(qual, callee)] = idx + 1
        sites.append(_Site(module, qual, idx, callee, lineno, node))
    return sites, tree


@functools.cache
def _discover() -> tuple[tuple[_Site, ...], dict[str, ast.AST]]:
    """Sites plus the exact trees they were found in.

    Cached, and the trees are handed back rather than re-parsed per caller:
    ``_locked_body`` matches the acquisition node by IDENTITY, so a second
    ``ast.parse`` of the same file produces nodes that are equal in shape and
    match nothing.
    """
    sites: list[_Site] = []
    trees: dict[str, ast.AST] = {}
    for rel, path in _scan_files():
        found, tree = sites_in_source(path.read_text(encoding="utf-8"), rel)
        trees[rel] = tree
        sites.extend(found)
    return tuple(sites), trees


def discover_sites() -> list[_Site]:
    """Every C0 acquisition in the package, measured from the tree."""
    return list(_discover()[0])


#: ``key → (classification, dominance_mode, why)``. ``dominance_mode`` is read
#: only for :data:`RUNS_SWAP_PRELUDE`: ``"first"`` (the prelude is the first
#: executable statement of the locked body), ``"lock_loop"`` (the one
#: batch site whose lock acquisition is itself a loop) or ``"consent_first"``
#: (the user-tier delete, where recovery is a host write and must follow
#: consent) — see the module note on dominance. Every row states WHY in its own words; a row with no reason is
#: how an unexamined site sneaks in wearing a classification.
C0_SITES: dict[tuple[str, str, int, str], tuple[str, str, str]] = {
    # ── RUNS_SWAP_PRELUDE — C0 over a skills canonical ──────────────────
    ("context/pull_apply.py", "_commit_skills", 0, "canonical_lock_shared_budget"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Pull commit writes the skills canonical (new + overwrite); prelude leads "
        "the locked body, then the overwrite branch forwards the shared C0→C1 "
        "budget to the snapshot. Was canonical_sidecar_lock until PR-G4b needed "
        "the remaining-budget callable for create_tree_version.",
    ),
    ("context/skills.py", "copy_skill", 0, "_file_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Public copy entry point; stages+promotes into a skills canonical.",
    ),
    ("context/skills.py", "generate_all_skills", 0, "_file_lock"): (
        RUNS_SWAP_PRELUDE,
        "lock_loop",
        "project_shared push: acquires N destination locks in an ExitStack loop, "
        "then recovers per destination, so no single statement can be first — "
        "the batch cannot recover a destination before it holds every lock "
        "(#1229 all-or-nothing).",
    ),
    ("context/skills.py", "generate_all_skills", 1, "_file_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Non-shared push: one destination lock, prelude leads the locked body.",
    ),
    ("context/skills.py", "extract_skills_to_canonical", 0, "_file_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Reverse import writes the canonical; wired in G4a-3a.",
    ),
    ("context/transfer.py", "transfer_artifact", 0, "acquire_canonical_locks"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Cross-scope transfer MOVES the tree; recovers both roots (G4a-3b).",
    ),
    ("context/bundle.py", "export_artifact_bundle", 0, "canonical_sidecar_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Bundle export READS the whole tree under the lock; a mid-swap source would "
        "otherwise be packed half-rendered (ADR-0037 §4).",
    ),
    ("context/bundle.py", "receive_artifact_bundle", 0, "canonical_sidecar_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Bundle receipt materializes and promotes a canonical; recovery must precede "
        "the in-lock collision re-check (ADR-0037 §6).",
    ),
    ("context/install.py", "_install_asset", 0, "canonical_lock_shared_budget"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Wiki install materializes the canonical; kind-gated (G4a-3b).",
    ),
    ("context/install.py", "_apply_update", 0, "canonical_lock_shared_budget"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Wiki update overwrites the canonical; kind-gated (G4a-3b).",
    ),
    ("context/install.py", "_apply_pinned_install", 0, "canonical_lock_shared_budget"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Pinned install writes the canonical; kind-gated (G4a-3b).",
    ),
    (
        "context/_validation_seed.py",
        "seed_adr0026_validation_states",
        0,
        "canonical_sidecar_lock",
    ): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Seeder writes a canonical skill (can target a live project with --force).",
    ),
    (
        "context/_validation_seed.py",
        "seed_adr0026_validation_states",
        1,
        "canonical_sidecar_lock",
    ): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Second seeded skill; same reasoning as the first.",
    ),
    ("web/routes/context_skills.py", "create_skill._create_locked", 0, "canonical_sidecar_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Web create materializes the canonical directory (G4a-3b).",
    ),
    ("web/routes/context_skills.py", "update_skill._update_locked", 0, "canonical_sidecar_lock"): (
        RUNS_SWAP_PRELUDE,
        "first",
        "Web update rewrites SKILL.md inside the canonical (G4a-3b).",
    ),
    ("web/routes/context_skills.py", "delete_skill._delete_locked", 0, "canonical_sidecar_lock"): (
        RUNS_SWAP_PRELUDE,
        "consent_first",
        "Web delete removes the canonical tree (G4a-3b). The ONE site where the "
        "prelude may not lead: recovery writes under the host root, and a "
        "user-tier delete of a mid-swap artifact discloses nothing from "
        "presence alone, so an unconfirmed request would have its host state "
        "mutated before the locked gate could refuse it (PR review). The gate "
        "runs first and is marker-aware, so recovery can only produce a path "
        "the user already consented to.",
    ),
    # ── EXEMPT — a canonical name lock that never covers a skills tree ───
    ("context/_canonical_txn.py", "write_canonical_locked", 0, "canonical_sidecar_lock"): (
        EXEMPT,
        "",
        "Single canonical FILE writer (the agents/commands shape). Its own "
        "docstring records that the skills tree precondition belongs to "
        "pull_apply under pull_apply's lock, and skills overwrite is refused "
        "here. Deliberately NOT INFRASTRUCTURE: it is a writer, not a lock "
        "primitive, so a future skills path through it must show up as a "
        "reclassification in review.",
    ),
    ("context/migrate.py", "migrate_one", 0, "canonical_sidecar_lock"): (
        EXEMPT,
        "",
        "flat→dir layout migration. Skills have no flat layout (see "
        "_detect_source_scope), so this never covers a skills canonical.",
    ),
    ("context/migrate.py", "adopt_flat_to_dir", 0, "canonical_sidecar_lock"): (
        EXEMPT,
        "",
        "The adopt half of the same flat→dir path; flat-only, so never skills.",
    ),
    ("context/mcp_servers.py", "generate_all_mcp_servers", 0, "_file_lock"): (
        EXEMPT,
        "",
        "mcp_servers domain — a .mcp.json target, no directory artifact and no swap protocol.",
    ),
    ("context/migrate.py", "_acquire_pair_lock", 0, "_file_lock"): (
        EXEMPT,
        "",
        "Path-keyed pair lock, now used only by mcp_servers_copy (skills and "
        "the artifact kinds moved to name-keyed acquire_canonical_locks in "
        "PR-B2a). Same-path degenerate branch.",
    ),
    ("context/migrate.py", "_acquire_pair_lock", 1, "_file_lock"): (
        EXEMPT,
        "",
        "Two-path branch of the same mcp_servers_copy pair lock.",
    ),
    ("context/migrate.py", "_acquire_pair_lock", 2, "_file_lock"): (
        EXEMPT,
        "",
        "Second lock of that same two-path branch.",
    ),
    ("web/routes/_atomic_kind.py", "create_artifact._create_locked", 0, "canonical_sidecar_lock"): (
        EXEMPT,
        "",
        "Parametrized agents/commands CRUD (skills have their own router).",
    ),
    ("web/routes/_atomic_kind.py", "update_artifact._update_locked", 0, "canonical_sidecar_lock"): (
        EXEMPT,
        "",
        "Same agents/commands router.",
    ),
    ("web/routes/_atomic_kind.py", "delete_artifact._delete_locked", 0, "canonical_sidecar_lock"): (
        EXEMPT,
        "",
        "Same agents/commands router.",
    ),
    ("web/routes/context_versions.py", "create_artifact_version", 0, "versioning_op_locked"): (
        EXEMPT,
        "",
        "Version WRITES are refused for skills before the lock (ADR-0030 §10 "
        "read-only surface, PR-G3), so this C0 only ever covers agents/commands.",
    ),
    ("web/routes/context_versions.py", "promote_artifact_label", 0, "versioning_op_locked"): (
        EXEMPT,
        "",
        "Same read-only-for-skills gate as create.",
    ),
    ("web/routes/context_versions.py", "delete_artifact_label", 0, "versioning_op_locked"): (
        EXEMPT,
        "",
        "Same read-only-for-skills gate as create.",
    ),
    ("cli/context_cmd.py", "version_create_cmd", 0, "versioning_op_locked"): (
        EXEMPT,
        "",
        "CLI twin of the version write surface; skills refused before the lock.",
    ),
    ("cli/context_cmd.py", "version_promote_cmd", 0, "versioning_op_locked"): (
        EXEMPT,
        "",
        "Same; skills refused before the lock.",
    ),
    ("cli/context_cmd.py", "version_delete_label_cmd", 0, "versioning_op_locked"): (
        EXEMPT,
        "",
        "Same; skills refused before the lock.",
    ),
    # ── NON_C0 — a sidecar lock, but not a canonical NAME lock ───────────
    ("context/versioning.py", "create_version", 0, "_file_lock"): (
        NON_C0,
        "",
        "C1: the versions.json sidecar, taken UNDER C0 by ADR-0030 §6 order.",
    ),
    ("context/versioning.py", "create_tree_version", 0, "_file_lock"): (
        NON_C0,
        "",
        "C1 versions.json for the tree store; the caller already holds C0.",
    ),
    ("context/versioning.py", "promote_label", 0, "_file_lock"): (NON_C0, "", "C1 versions.json."),
    ("context/versioning.py", "delete_label", 0, "_file_lock"): (NON_C0, "", "C1 versions.json."),
    ("context/lockfile.py", "Lockfile.upsert_entry", 0, "_file_lock"): (
        NON_C0,
        "",
        "The project lock.json, one file per project — not per artifact name.",
    ),
    ("context/lockfile.py", "Lockfile.remove_entry", 0, "_file_lock"): (
        NON_C0,
        "",
        "Same project lock.json.",
    ),
    ("context/projects.py", "KnownProjectsStore.add_with_status", 0, "_file_lock"): (
        NON_C0,
        "",
        "The known-projects registry file.",
    ),
    ("context/projects.py", "KnownProjectsStore.remove_by_scope_id", 0, "_file_lock"): (
        NON_C0,
        "",
        "Same registry file.",
    ),
    ("context/projects.py", "KnownProjectsStore.update_entry_by_scope_id", 0, "_file_lock"): (
        NON_C0,
        "",
        "Same registry file.",
    ),
    ("context/settings.py", "generate_all_settings", 0, "_file_lock"): (
        NON_C0,
        "",
        "Runtime settings.json targets (and a symlinked target's destination) — "
        "settings are not canonical artifacts.",
    ),
    ("context/settings_copy.py", "apply_hook_copy", 0, "_file_lock"): (
        NON_C0,
        "",
        "Hook-copy settings targets and a symlinked target's destination (same settings domain).",
    ),
    ("context/settings_migrate.py", "apply_migration", 0, "_file_lock"): (
        NON_C0,
        "",
        "Settings tier migration, tiers and a symlinked tier's destination (same settings domain).",
    ),
    ("web/routes/settings_sync.py", "_locked_cas_write", 0, "_file_lock"): (
        NON_C0,
        "",
        "Settings CAS write on the web side, and a symlinked file's destination.",
    ),
    ("config.py", "_config_write_lock", 0, "_file_lock"): (
        NON_C0,
        "",
        "The user config.json.",
    ),
    ("cli/memory.py", "_add", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory FILE lock (L2) — the memory domain, not context artifacts.",
    ),
    ("cli/agent_cmd.py", "_run_share", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory FILE lock (L2) — the day file `mm agent share` appends to. "
        "Added with the #2005 namespace guard, which has to inspect the same "
        "file the append lands in.",
    ),
    ("cli/shell.py", "_cmd_add", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory FILE lock (L2) — the day file shell ``add`` appends to, held "
        "across the preflight, the append and the re-index so the preflight's "
        "answer still describes the file the re-index reads.",
    ),
    (
        "langchain_memtomem/store.py",
        "MemtomemPipelineStore._item_lock",
        0,
        "async_writable_memory_file_lock",
    ): (
        MEMORY_L2,
        "",
        "The adapter holds the projection's runtime and adjacent locks through lock_held reindex.",
    ),
    ("langchain_memtomem/store.py", "MemtomemPipelineStore._item_lock", 0, "async_file_lock"): (
        MEMORY_L2,
        "",
        "Compatibility with older cores whose protected index still creates the adjacent sidecar.",
    ),
    ("integrations/langgraph.py", "MemtomemStore.add", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory FILE lock (L2) — the adapter's append target, same span as "
        "``mm add``. Added with the #2005 namespace guard (this path held no "
        "lock at all before).",
    ),
    ("cli/memory_doctor_cmd.py", "_apply_fix", 0, "writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory index file.",
    ),
    ("cli/review_cmd.py", "_decide", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2).",
    ),
    ("indexing/engine.py", "IndexEngine._locked_index", 0, "async_noncreating_file_lock"): (
        MEMORY_L2,
        "",
        "Per-memory-file indexing lock. Extracted from ``_index_file_locked`` "
        "in #2105 so the engine-wide file-concurrency slot is taken above it; "
        "still the only place the engine acquires L2. Never creates the "
        "parent (#4037).",
    ),
    ("indexing/engine.py", "IndexEngine._locked_index", 0, "async_detached_source_lock"): (
        MEMORY_L2,
        "",
        "Detached lock (L2d) for every indexed source: "
        "``index_file`` accepts any path, and no sidecar is created beside "
        "one memtomem was only asked to read.",
    ),
    ("indexing/engine.py", "IndexEngine._locked_index", 0, "async_existing_memory_file_lock"): (
        MEMORY_L2,
        "",
        "The same source's adjacent sidecar, taken only if a writer already "
        "left one. Entered after the detached lock.",
    ),
    ("tools/day_files.py", "split_day_file", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2), the day file being split (ADR-0051). The new entry files "
        "take none: they are created exclusively, under names that follow from it.",
    ),
    (
        "tools/entry_replacement.py",
        "EntryReplacement.prepare",
        0,
        "async_writable_memory_file_lock",
    ): (
        MEMORY_L2,
        "",
        "Memory file (L2), the new entry file of an ADR-0051 edit. Nested in the "
        "L2 of the file it replaces, and the one place two are taken apart from "
        "each other: the new name is random and not on disk yet, so no other "
        "holder can be waiting for it while it waits for the old file.",
    ),
    ("server/tools/memory_crud.py", "_locked_chunk", 0, "async_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2), degrading form (#2346). This span is reached for a "
        "DELETE as well as an edit, and a chunk can outlive the directory its "
        "source lived in — taking the sidecar there would mkdir the removed "
        "directory back just to lock a delete. L1 is still held above it, so "
        "the degraded cell keeps this server's own per-file exclusion.",
    ),
    ("server/tools/memory_crud.py", "_mem_add_core", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2).",
    ),
    ("server/tools/memory_crud.py", "mem_delete", 0, "async_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2), degrading form (#2346) — the source_file= branch. "
        "``_validate_path`` resolves and range-checks but never stats, so "
        "'clean up the rows for the file I deleted' arrives here with the "
        "parent gone. The branch removes no bytes, and before the fix the "
        "sidecar acquire could FAIL it outright wherever the directory is "
        "simply absent, such as an unmounted store.",
    ),
    ("server/tools/memory_crud.py", "_save_batch_entry", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2), one new entry file of a batch (ADR-0051).",
    ),
    (
        "server/tools/memory_crud.py",
        "_batch_add_entry_files",
        0,
        "async_writable_memory_file_lock",
    ): (
        MEMORY_L2,
        "",
        "Not a memory file: a name of its own beside them, one per keyed batch, held "
        "outside that batch's entry files so that a repeat waits for a running call.",
    ),
    ("server/tools/memory_crud.py", "_undo_created_entries", 0, "async_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2), one at a time: the new files a failed batch removes. "
        "Degrading form, since a removed directory leaves nothing to undo.",
    ),
    ("server/tools/memory_crud.py", "mem_batch_add", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2).",
    ),
    (
        "server/tools/hermes_mirror.py",
        "mem_hermes_mirror_apply",
        0,
        "async_writable_memory_file_lock",
    ): (
        MEMORY_L2,
        "",
        "Memory file (L2): the derived Hermes mirror file, rewritten and re-indexed under it.",
    ),
    ("server/tools/session.py", "_write_summary_archive", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2): the session summary archive, written and indexed under one "
        "hold so no other indexer reaches it first (#3340).",
    ),
    ("tools/memory_mutation.py", "locked_source_chunk", 0, "async_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2), degrading form (#2346) — the surface-neutral web/CLI "
        "span, the one of the three with no L1 above it, so the in-process "
        "layer the degraded cell keeps is its ONLY serializer.",
    ),
    ("web/routes/system_indexing.py", "add_memory", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2) on the web side.",
    ),
    ("web/routes/scratch.py", "promote_scratch", 0, "async_writable_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2) — scratch promotion appends and re-indexes the target.",
    ),
    ("context/_atomic.py", "async_writable_memory_file_lock", 0, "async_file_lock"): (
        MEMORY_L2,
        "",
        "The adjacent part of a writable single-file hold.",
    ),
    ("context/_atomic.py", "writable_memory_file_lock", 0, "_file_lock"): (
        MEMORY_L2,
        "",
        "Synchronous repair also holds the adjacent sidecar.",
    ),
    ("context/_atomic.py", "async_writable_memory_file_lock", 0, "async_detached_source_lock"): (
        MEMORY_L2,
        "",
        "A single writable source takes its runtime key before its adjacent sidecar.",
    ),
    ("context/_atomic.py", "async_memory_file_lock", 0, "async_detached_source_lock"): (
        MEMORY_L2,
        "",
        "The CRUD span shares that runtime key even when the parent disappears.",
    ),
    ("cli/context_cmd.py", "_memory_migrate_run", 0, "async_detached_source_lock"): (
        MEMORY_L2,
        "",
        "All migration sources and destinations, before any adjacent sidecar.",
    ),
    ("cli/context_cmd.py", "_memory_migrate_run", 0, "async_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2) — ``mm context memory-migrate`` takes the source and "
        "target sidecars of every planned move under one shared deadline. "
        "Invisible to this guard until #2130 taught the taint analysis about "
        "containers filled by ``.add()``; it had been building its keys from "
        "unresolved paths the whole time.",
    ),
    (
        "services/namespace_management.py",
        "_coordinated_mutation",
        0,
        "async_noncreating_file_lock",
    ): (
        MEMORY_L2,
        "",
        "Memory file (L2) — the namespace-mutation service freezes every "
        "affected source under one shared deadline. Was invisible to this "
        "guard while its keys were built in the ``_lockable_sources`` helper; "
        "#2130 moved the ``memory_lock_path`` calls into this function so the "
        "builder and the acquire share a scope.",
    ),
    (
        "services/namespace_management.py",
        "_coordinated_mutation",
        0,
        "async_detached_source_lock",
    ): (
        MEMORY_L2,
        "",
        "Detached lock (L2d) of every source in the namespace mutation, "
        "each key once, before any adjacent sidecar.",
    ),
    (
        "services/namespace_management.py",
        "_coordinated_mutation",
        0,
        "async_existing_memory_file_lock",
    ): (
        MEMORY_L2,
        "",
        "Adjacent sidecar of such a source, taken only if it is already "
        "there, in the same sorted pass as the managed sources' sidecars.",
    ),
    ("tools/header_migration.py", "apply_header_migrations", 0, "async_memory_file_lock"): (
        MEMORY_L2,
        "",
        "Memory file (L2) — pre-#2762 header migration locks each writable "
        "markdown file across its bound pre-image read, in-place rewrite, and re-index.",
    ),
    # ── INFRASTRUCTURE — the lock-composition helpers themselves ─────────
    ("context/_canonical_txn.py", "canonical_sidecar_lock", 0, "_file_lock"): (
        INFRASTRUCTURE,
        "",
        "THE primitive every wrapper funnels through. An intra-function "
        "analysis here cannot know whether a given caller targets skills, so "
        "treating this one line as 'the' acquisition site would make every "
        "wrapper-based writer invisible.",
    ),
    ("context/_canonical_txn.py", "acquire_canonical_locks", 0, "_file_lock"): (
        INFRASTRUCTURE,
        "",
        "The multi-lock loop inside the same module.",
    ),
    ("context/_canonical_txn.py", "canonical_lock_shared_budget", 0, "canonical_sidecar_lock"): (
        INFRASTRUCTURE,
        "",
        "Wrapper-to-wrapper delegation.",
    ),
    ("context/_canonical_txn.py", "versioning_op_locked", 0, "canonical_sidecar_lock"): (
        INFRASTRUCTURE,
        "",
        "Wrapper-to-wrapper delegation.",
    ),
}

#: The ten sites PR-G4a-3b was written to fix, plus the four G4a-3a already
#: wired. Discovery must be a SUPERSET of this — the list is a floor, never the
#: scope (#1866). Its own history is the argument: the design note's by-surface
#: census omitted ``copy_skill`` for three revisions.
KNOWN_SKILLS_C0_SITES: frozenset[tuple[str, str]] = frozenset(
    {
        ("web/routes/context_skills.py", "create_skill._create_locked"),
        ("web/routes/context_skills.py", "update_skill._update_locked"),
        ("web/routes/context_skills.py", "delete_skill._delete_locked"),
        ("context/install.py", "_install_asset"),
        ("context/install.py", "_apply_update"),
        ("context/install.py", "_apply_pinned_install"),
        ("context/bundle.py", "export_artifact_bundle"),
        ("context/bundle.py", "receive_artifact_bundle"),
        ("context/transfer.py", "transfer_artifact"),
        ("context/_validation_seed.py", "seed_adr0026_validation_states"),
        ("context/skills.py", "copy_skill"),
        ("context/skills.py", "generate_all_skills"),
        ("context/skills.py", "extract_skills_to_canonical"),
        ("context/pull_apply.py", "_commit_skills"),
    }
)


def _enter_context_stack(module_tree: ast.AST, site: _Site) -> str | None:
    """``<stack>`` when the acquisition is ``<stack>.enter_context(<acquisition>)``."""
    for node in ast.walk(module_tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "enter_context"
            and isinstance(node.func.value, ast.Name)
            and any(sub is site.node for arg in node.args for sub in ast.walk(arg))
        ):
            return node.func.value.id
    return None


def _locked_body(module_tree: ast.AST, site: _Site) -> list[ast.stmt] | None:
    """The body this acquisition guards.

    Two shapes, because the tree has two:

    * ``with <acquisition>:`` — the ``with`` body, the common case.
    * ``<stack>.enter_context(<acquisition>)`` — an ``ExitStack``, where the
      guarded region is whatever block the stack is scoped to. Preference order
      is ``with <stack>:`` (the push/import paths build the stack, then enter
      it) and otherwise ``with ExitStack() as <stack>:`` (the batch push, where
      the stack IS the ``with``). Resolving this rather than declaring the shape
      unsupported matters: those three sites are the ones that hold N locks at
      once, i.e. the ones whose ordering is hardest to eyeball.
    """
    for node in ast.walk(module_tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        for item in node.items:
            for sub in ast.walk(item.context_expr):
                if sub is site.node:
                    return node.body

    stack_name = _enter_context_stack(module_tree, site)
    if stack_name is None:
        return None
    binder: list[ast.stmt] | None = None
    for node in ast.walk(module_tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        for item in node.items:
            if isinstance(item.context_expr, ast.Name) and item.context_expr.id == stack_name:
                return node.body
            if (
                isinstance(item.optional_vars, ast.Name)
                and item.optional_vars.id == stack_name
                and any(sub is site.node for sub in ast.walk(node))
            ):
                binder = node.body
    return binder


def _leading_calls(body: list[ast.stmt]) -> set[str]:
    """Callee names reachable as the FIRST executable step of *body*.

    A ``try:`` that leads the body is descended into — that is how two shipping
    sites spell "run the prelude first", wrapping it to convert the refusal into
    a typed per-item skip. Anything else (an assignment, an ``if``, a ``for``, a
    probe) ends the walk, which is the point: those are exactly the
    pre-recovery reads §10 forbids. A ``for`` is deliberately NOT descended
    into here — its iterator is evaluated first, and a zero-iteration loop runs
    the prelude never; the loop-shaped sites are classified ``lock_loop`` and
    checked by :func:`_prelude_precedes_any_work` instead (Codex code gate).
    """
    names: set[str] = set()
    while body:
        head = body[0]
        if isinstance(head, ast.Expr):
            name = _callee_name(head.value.func) if isinstance(head.value, ast.Call) else None
            if name:
                names.add(name)
            return names
        if isinstance(head, ast.Try):
            body = head.body
            continue
        return names
    return names


def _prelude_follows_consent(body: list[ast.stmt]) -> bool:
    """The ``consent_first`` mode: consent is settled before recovery runs.

    Recovery is itself a **mutation** — under the user tier it writes below
    ``~/.memtomem``. A user-tier delete of a mid-swap artifact has an empty
    presence-derived pending list, so an unconfirmed request would sail through
    the host-write gate, and a prelude placed first would restore the tree and
    clear the transients before the locked gate could refuse (PR review). So
    that one site gates first and recovers second.

    Two conditions, and the first is what makes the exception provable rather
    than asserted: a ``host_write_gate`` call must appear BEFORE the prelude
    (the site really is gating), and nothing outside
    :data:`_CONSENT_FIRST_ALLOWED` may run before it (the gate's inputs are
    reads; no tree is touched). Ordering the prelude after the gate stays safe
    for the disclosure because the gate's target list is marker-aware: recovery
    can only materialize a path the user already consented to.
    """
    calls = [
        node
        for node in ast.walk(ast.Module(body=body, type_ignores=[]))
        if isinstance(node, ast.Call)
    ]
    saw_gate = False
    for node in sorted(calls, key=lambda n: (n.lineno, n.col_offset)):
        name = _callee_name(node.func)
        if name in _PRELUDES:
            return saw_gate
        if name == "host_write_gate":
            saw_gate = True
            continue
        if name not in _CONSENT_FIRST_ALLOWED:
            return False
    return False


def _prelude_precedes_any_work(body: list[ast.stmt]) -> bool:
    """Whether the prelude runs before ANY call that is not lock machinery.

    The ``lock_loop`` mode, for a body whose acquisition is itself a loop over
    ``enter_context`` — no single statement can be first there, because the
    batch cannot recover a destination until it holds every lock.

    Checked against an ALLOWLIST (:data:`_PRE_PRELUDE_ALLOWED`). The earlier
    blocklist-of-mutators form was not a dominance check: it passed any write
    it had not been told about, and passed every filesystem *read* by
    construction — including the ``exists()`` probe whose pre-recovery answer is
    the whole problem.
    """
    calls = [
        node
        for node in ast.walk(ast.Module(body=body, type_ignores=[]))
        if isinstance(node, ast.Call)
    ]
    # SOURCE order, not ``ast.walk`` order — the walk is breadth-first, so
    # "the first Call it yields" is a different claim entirely (and one that
    # silently accepts a probe nested a level deeper than the prelude).
    for node in sorted(calls, key=lambda n: (n.lineno, n.col_offset)):
        name = _callee_name(node.func)
        if name in _PRELUDES:
            return True
        if name not in _PRE_PRELUDE_ALLOWED:
            return False
    return False


def test_every_c0_site_is_classified() -> None:
    """Discovery is the contract; the registry only explains what it found."""
    sites = discover_sites()
    unclassified = [
        f"{s.module}:{s.lineno} {s.qualname} #{s.occurrence} {s.callee}"
        for s in sites
        if s.key not in C0_SITES
    ]
    assert not unclassified, (
        "unclassified canonical-lock acquisition — classify it in C0_SITES with a "
        "written reason. A skills-capable C0 must ALSO run "
        "skills.run_swap_prelude first (ADR-0030 §10):\n  " + "\n  ".join(unclassified)
    )
    stale = sorted(set(C0_SITES) - {s.key for s in sites})
    assert not stale, f"C0_SITES rows no longer present in the tree: {stale}"


#: The one approved key builder for the memory-file (L2) domain, and the
#: builders that must never key one — ``_lock_path_for`` keys on the path as
#: given (the #2130 bug) and ``canonical_lock_path`` keys on an artifact NAME.
_MEMORY_KEY_BUILDER = frozenset({"memory_lock_path"})
_NON_MEMORY_KEY_BUILDERS = frozenset({"_lock_path_for", "canonical_lock_path"})


def _derived_from(fn: ast.AST, builders: frozenset[str]) -> set[str]:
    """Names in *fn* carrying a path from *builders*, plus the builders."""
    return _canonical_path_vars(fn, builders) | set(builders)


def _imported_as(tree: ast.AST, canonical: frozenset[str]) -> frozenset[str]:
    """Local names an IMPORT in this module binds to one of *canonical*.

    Provenance, not spelling. Two ways a name lies about what it holds, and
    only an import-derived set closes both:

    * ``from … import _lock_path_for as memory_lock_path`` — the wrong builder
      under the right-looking name;
    * ``def memory_lock_path(p): return _lock_path_for(p)`` — a local wrapper
      wearing the approved name. ``_alias_expand`` cannot catch this one: it
      seeds every canonical name as mapping to itself, so the literal spelling
      is approved no matter what actually binds it.

    So the approved set is built from imports only, and :func:`_rebound_names`
    subtracts anything the module also binds itself.
    """
    bound: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        for alias in node.names:
            if alias.name.rsplit(".", 1)[-1] in canonical:
                bound.add(alias.asname or alias.name.rsplit(".", 1)[-1])
    return frozenset(bound)


def _rebound_names(tree: ast.AST) -> frozenset[str]:
    """Names this module binds itself — ``def``, ``class``, assignment, param.

    A name that is both imported and rebound cannot be trusted to hold the
    import at the point of use, so the approved set drops it and the site is
    reported rather than assumed compliant.
    """
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            args = getattr(node, "args", None)
            if args is not None:
                for arg in (
                    list(args.posonlyargs)
                    + list(args.args)
                    + list(args.kwonlyargs)
                    + ([args.vararg] if args.vararg else [])
                    + ([args.kwarg] if args.kwarg else [])
                ):
                    bound.add(arg.arg)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                bound |= _bound_names(target)
    return frozenset(bound)


def _memory_data_path_offense(fn: ast.AST, arg: ast.expr | None, tree: ast.AST) -> str | None:
    """Why *arg* is not a valid DATA path for a :data:`_DATA_PATH_WRAPPERS` call.

    The mirror image of :func:`_memory_l2_offense`. Those wrappers build the
    key themselves, so a caller that kept its old ``memory_lock_path(f)``
    argument through the conversion produces
    ``memory_lock_path(memory_lock_path(f))`` — ``..note.md.lock.lock``, a
    silently *different* lock with no error anywhere. That is the exact mistake
    converting a site invites, which is why ``memory_lock_path`` is banned here
    alongside the two builders the L2 rule already bans.

    Known blind spot, stated rather than papered over: the trace is
    intra-function, so a sidecar arriving through a parameter, a module
    constant, or an untracked helper's return value reads as a data path. That
    is the same limit the L2 rule carries (see its "Because the trace is
    intra-function…" note) and it is narrower here, because these wrappers key
    on whatever they are handed rather than on a key the caller composed.
    ``test_data_path_rule_cannot_see_across_a_parameter`` pins it.
    """
    if arg is None:
        return "data path not visible (bare reference)"
    banned = _imported_as(tree, _LOCK_PATH_BUILDERS) | _LOCK_PATH_BUILDERS
    if _mentions(arg, _derived_from(fn, banned)):
        return "keyed on a lock-path builder; pass the DATA path"
    return None


def _memory_l2_offense(
    fn: ast.AST,
    arg: ast.expr | None,
    tree: ast.AST,
    callee: str = "",
    *,
    builder_module: bool = False,
) -> str | None:
    """Why *arg* is not a valid memory-file (L2) key, or ``None`` if it is.

    The single home of the MEMORY_L2 rule, shared by the package scan and the
    synthetic mutation tests below — a synthetic test that only exercised the
    taint helpers would stay green if this logic were deleted outright.

    Two acquire forms, opposite polarity. A raw ``async_file_lock`` composes
    its own key and must compose it with ``memory_lock_path``; a data-path
    wrapper composes the key for you and must therefore *not* be handed one.
    """
    if callee in _DATA_PATH_WRAPPERS:
        return _memory_data_path_offense(fn, arg, tree)
    approved = _imported_as(tree, _MEMORY_KEY_BUILDER) - _rebound_names(tree)
    if builder_module:
        # In the defining module the real builder is local. A binding in
        # the acquiring function would still shadow it.
        approved |= _MEMORY_KEY_BUILDER - _rebound_names(fn)
    # Banned keeps the canonical spellings on top of the imported ones: a
    # locally defined ``_lock_path_for`` is reported rather than waved through,
    # which is the fail-safe direction for a lock-key rule.
    banned = _imported_as(tree, _NON_MEMORY_KEY_BUILDERS) | _NON_MEMORY_KEY_BUILDERS
    if arg is None or not approved or not _mentions(arg, _derived_from(fn, approved)):
        return "not keyed on memory_lock_path"
    if banned and _mentions(arg, _derived_from(fn, banned)):
        return "also keyed on a non-memory builder"
    return None


def _first_arg(node: ast.AST) -> ast.expr | None:
    """The acquisition's first positional argument, or ``None`` if it has none.

    ``getattr`` rather than ``node.args``: Form 1 and the bare-reference half of
    Form 3 record an ``ast.Name``/``ast.Attribute``, which has no ``.args`` at
    all. Reading it directly would raise ``AttributeError`` — a crash the
    caller would have to read as a guard bug rather than as the finding it is.
    """
    args = getattr(node, "args", None)
    return args[0] if args else None


def _function_containing(tree: ast.AST, lineno: int) -> ast.AST | None:
    """Innermost function whose body spans *lineno*."""
    best, best_start = None, -1
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.lineno <= lineno <= getattr(node, "end_lineno", node.lineno) and (
            node.lineno > best_start
        ):
            best, best_start = node, node.lineno
    return best


def test_memory_l2_sites_key_on_the_resolved_path() -> None:
    """Every memory-FILE (L2) acquire must build its key with
    ``memory_lock_path``, never bare ``_lock_path_for`` (#2130).

    The invariant is one physical file, one sidecar. ``IndexEngine`` keys on
    the resolved path, so a caller that keys on an unresolved one takes a
    *different* lockfile for the same file whenever a symlink is in the way —
    a CRUD span on ``.alias.md.lock`` does not exclude an indexer holding
    ``.target.md.lock``, and since #2105 the bulk path holds no ``_index_lock``
    to fall back on. Six sites were doing exactly that.

    Scope comes from the registry, which ``test_every_c0_site_is_classified``
    keeps honest: a new memory-file acquire cannot be added without being
    classified, and classifying it ``MEMORY_L2`` lands it here. Enumerating the
    call sites by hand and then guarding that same enumeration would certify
    itself (#1866) — and would have missed ``_memory_migrate_run``, which this
    guard could not even see until #2130.

    The check is function-scoped. For a raw acquire it has TWO halves, because
    either alone is satisfiable by a bug:

    * **positive** — the locked path must trace back to a ``memory_lock_path``
      call in the function that takes the lock. Banning ``_lock_path_for``
      alone would leave ``canonical_lock_path`` — which keys on the artifact
      NAME and resolves only the root — as a passing substitute that
      reintroduces the very same split.
    * **negative** — it must NOT also trace back to one of those other
      builders. Taint through a container is existential (one good insertion
      marks the whole set), so a batch that fills ``paths`` from
      ``memory_lock_path`` *and* ``canonical_lock_path`` would satisfy the
      positive half while locking half its files on the wrong key. That is a
      live shape: ``_memory_migrate_run`` inserts a source key and a target
      key into one set.

    A :data:`_DATA_PATH_WRAPPERS` acquire is judged by the mirror rule instead
    (:func:`_memory_data_path_offense`): those build the key themselves from a
    DATA path, so the requirement inverts — the argument must NOT trace to a
    builder, because handing one in keys ``..note.md.lock.lock``, a valid path
    and a silently different lock. Same invariant, opposite polarity; the
    dispatch lives in :func:`_memory_l2_offense` so there is still one home.

    Because the trace is intra-function, every memory-file acquire must build
    its own key rather than receive one (see ``IndexEngine._locked_index`` and
    ``namespace_management._coordinated_mutation``, both moved for this) — and,
    on the mirror half, a key arriving from outside the function reads as a
    data path and is not reported. That limit is pinned rather than implied by
    ``test_data_path_rule_cannot_see_across_a_parameter``.
    """
    sites, trees = _discover()
    offenders: list[str] = []
    for site in sites:
        if C0_SITES.get(site.key, ("", "", ""))[0] != MEMORY_L2:
            continue
        fn = _function_containing(trees[site.module], site.lineno)
        if fn is None:
            offenders.append(f"{site.module}:{site.lineno} {site.qualname} (no enclosing function)")
            continue
        arg = _first_arg(site.node)
        offense = _memory_l2_offense(
            fn,
            arg,
            trees[site.module],
            site.callee,
            builder_module=site.module == "context/_atomic.py",
        )
        if offense is not None:
            offenders.append(f"{site.module}:{site.lineno} {site.qualname} ({offense})")
    assert not offenders, (
        "memory-file (L2) acquire does not key on memory_lock_path; without it an "
        "alias and its target take different sidecars and do not serialize (#2130):\n  "
        + "\n  ".join(offenders)
    )


def _offense_for(source: str) -> str | None:
    """Run the MEMORY_L2 rule over one synthetic module's single acquisition."""
    sites, tree = sites_in_source(source, "synthetic.py")
    assert len(sites) == 1, f"expected exactly one discovered acquire, got {len(sites)}"
    fn = _function_containing(tree, sites[0].lineno)
    assert fn is not None
    arg = _first_arg(sites[0].node)
    return _memory_l2_offense(fn, arg, tree, sites[0].callee)


# ---- the data-path half of the MEMORY_L2 rule (#2346) ---------------------
#
# ``async_memory_file_lock`` builds the sidecar key from the DATA path it is
# handed, so the rule inverts: a caller must NOT hand it a key. The failure it
# guards is silent — ``memory_lock_path(memory_lock_path(f))`` is a perfectly
# valid path, just a different lock — so nothing but this rule would report it.


def test_data_path_helper_accepts_a_data_path() -> None:
    """The compliant shape must pass.

    Without this the three rejection tests below assert a constant: a rule that
    returned an offense unconditionally would satisfy all of them.
    """
    source = (
        "from memtomem.context._atomic import async_memory_file_lock\n"
        "async def span(note):\n"
        "    async with async_memory_file_lock(note, timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) is None


def test_data_path_helper_is_discovered_without_a_builder_in_its_argument() -> None:
    """Discovery must not depend on the argument being builder-derived.

    Form 2 fires only on a tainted first argument, which is exactly what this
    wrapper forbids — so registering it as a primitive would make every
    COMPLIANT call site invisible while the offending ones stayed visible, and
    the tree would pass with the rule policing nothing. Assert the site is
    found at all, and found under its own callee name so its registry key is
    distinct from the raw-primitive rows.
    """
    source = (
        "from memtomem.context._atomic import async_memory_file_lock\n"
        "async def span(note):\n"
        "    async with async_memory_file_lock(note, timeout=1):\n"
        "        pass\n"
    )
    sites, _tree = sites_in_source(source, "synthetic.py")
    assert [(s.qualname, s.callee) for s in sites] == [("span", "async_memory_file_lock")]


def test_data_path_helper_rejects_every_lock_path_builder() -> None:
    """Handing this wrapper a sidecar keys ``..note.md.lock.lock``.

    All three builders, not just ``memory_lock_path``: the conversion from a
    raw acquire is what invites this, and a site being converted may have been
    keyed on any of them (that is what the other half of this rule exists to
    catch). Drives the real validator, not the taint helpers under it.
    """
    for builder in ("memory_lock_path", "_lock_path_for", "canonical_lock_path"):
        source = (
            f"from memtomem.context._atomic import async_memory_file_lock, {builder}\n"
            "async def span(note):\n"
            f"    async with async_memory_file_lock({builder}(note), timeout=1):\n"
            "        pass\n"
        )
        assert _offense_for(source) == "keyed on a lock-path builder; pass the DATA path", builder


def test_data_path_helper_rejects_a_key_carried_by_a_variable() -> None:
    """One hop through a local must be reported too.

    The nested-call spelling is the obvious one; the two-statement spelling is
    what a real conversion produces, because the site already had a
    ``sidecar = memory_lock_path(...)`` line above its acquire. Matching only
    the nested form would wave the actual regression through.
    """
    source = (
        "from memtomem.context._atomic import async_memory_file_lock, memory_lock_path\n"
        "async def span(note):\n"
        "    sidecar = memory_lock_path(note)\n"
        "    async with async_memory_file_lock(sidecar, timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) == "keyed on a lock-path builder; pass the DATA path"


def test_data_path_helper_rejects_an_aliased_builder() -> None:
    """``import memory_lock_path as p`` must not launder the key.

    Provenance, not spelling — the same closure the other half relies on
    (:func:`_imported_as`), asserted on this half so a future refactor cannot
    drop it here while leaving it there.
    """
    source = (
        "from memtomem.context._atomic import async_memory_file_lock\n"
        "from memtomem.context._atomic import memory_lock_path as p\n"
        "async def span(note):\n"
        "    async with async_memory_file_lock(p(note), timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) == "keyed on a lock-path builder; pass the DATA path"


def test_data_path_helper_bare_reference_is_reported_not_assumed() -> None:
    """A reference handed to an executor has no visible argument.

    Form 1's lesson is that such a reference IS an acquisition; the rule's
    answer is to report it rather than pass it, because "no argument to
    inspect" and "a good argument" must not produce the same verdict.
    """
    source = (
        "import asyncio\n"
        "from memtomem.context._atomic import async_memory_file_lock\n"
        "async def span():\n"
        "    await asyncio.to_thread(async_memory_file_lock)\n"
    )
    assert _offense_for(source) == "data path not visible (bare reference)"


def test_data_path_rule_cannot_see_across_a_parameter() -> None:
    """The documented blind spot, pinned so it stays documented.

    The trace is intra-function, so a sidecar arriving as a parameter reads as
    a data path and this rule says nothing. Recording it as an expectation is
    the honest form: a later reader learns the guarantee's edge from a test
    rather than discovering it from a bug. Narrower than the same limit on the
    other half, because this wrapper composes the key itself — a caller has to
    go out of its way to build one to pass in.
    """
    source = (
        "from memtomem.context._atomic import async_memory_file_lock\n"
        "async def span(already_a_sidecar):\n"
        "    async with async_memory_file_lock(already_a_sidecar, timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) is None


def test_sidecar_lock_is_private_to_the_atomic_module() -> None:
    """``_sidecar_lock`` is the shared body, not a third entry point.

    It takes ``create_parent`` / ``degrade_on_missing_parent`` as plain
    booleans, so a caller reaching past the two public wrappers would be
    choosing the #1566 parent policy with none of the lock-order reasoning that
    justifies it — and it is invisible to every form above, since it is neither
    a wrapper nor a primitive. This is the containment the discovery forms do
    not provide.
    """
    offenders = [
        f"{rel}:{i}"
        for rel, path in _scan_files()
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        # Word-bounded: ``canonical_sidecar_lock`` is a different domain's
        # public wrapper and shares the substring.
        if re.search(r"\b_sidecar_lock\b", line) and rel != "context/_atomic.py"
    ]
    assert not offenders, (
        "_sidecar_lock is private to context/_atomic.py — take async_file_lock "
        "or async_memory_file_lock instead:\n  " + "\n  ".join(offenders)
    )


def test_only_coordinators_acquire_the_individual_source_lock_phases() -> None:
    offenders = [
        f"{rel}:{i} {name}"
        for rel, path in _scan_files()
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        for name, allowed in _LOCK_PHASE_USERS.items()
        if rel not in allowed and re.search(rf"\b{name}\b", line)
    ]
    assert not offenders, "Source lock phase outside its coordinator:\n  " + "\n  ".join(offenders)


@pytest.mark.parametrize("wrapper", sorted(_DATA_PATH_WRAPPERS))
def test_source_lock_wrappers_are_discovered_and_take_a_data_path(wrapper: str) -> None:
    """Each wrapper is an acquire and rejects a pre-built sidecar key."""
    prefix, timeout = (
        ("", "") if wrapper == "writable_memory_file_lock" else ("async ", ", timeout=1")
    )
    compliant = (
        f"from memtomem.context._atomic import {wrapper}, memory_lock_path\n"
        f"{prefix}def span(note):\n"
        f"    {prefix}with {wrapper}(note{timeout}):\n"
        "        pass\n"
    )
    sites, _tree = sites_in_source(compliant, "synthetic.py")
    assert [(s.qualname, s.callee) for s in sites] == [("span", wrapper)]
    assert _offense_for(compliant) is None

    keyed = compliant.replace(f"{wrapper}(note", f"{wrapper}(memory_lock_path(note)")
    assert _offense_for(keyed) is not None


def test_memory_l2_guard_rejects_the_other_builders() -> None:
    """The MEMORY_L2 rule must reject every non-``memory_lock_path`` key, not
    just ``_lock_path_for``.

    Synthetic source, and it drives the real validator rather than the taint
    helpers underneath it: a test that re-implemented the rule would stay green
    if the rule itself were deleted (``feedback_pin_test_mutation_validation``).
    Both substitutions are still *discovered* as acquisitions, so a
    negative-only guard would wave ``canonical_lock_path`` straight through.
    """
    for builder in ("_lock_path_for", "canonical_lock_path"):
        source = (
            f"from memtomem.context._atomic import {builder}, async_file_lock\n"
            "async def span(note):\n"
            f"    async with async_file_lock({builder}(note), timeout=1):\n"
            "        pass\n"
        )
        assert _offense_for(source) == "not keyed on memory_lock_path", builder


def test_memory_l2_guard_rejects_a_mixed_container() -> None:
    """A batch filling one container from ``memory_lock_path`` AND another
    builder must be rejected.

    Taint through a container is existential — one good insertion marks the
    whole set — so the positive half alone accepts this while half the batch
    locks on the wrong key. ``_memory_migrate_run`` inserts a source key and a
    target key into one set, so this is the shape it would regress into, not a
    hypothetical.
    """
    source = (
        "from memtomem.context._atomic import async_file_lock, memory_lock_path\n"
        "from memtomem.context._canonical_txn import canonical_lock_path\n"
        "async def batch(plan):\n"
        "    paths = set()\n"
        "    for entry in plan:\n"
        "        paths.add(memory_lock_path(entry['source']))\n"
        "        paths.add(canonical_lock_path(entry['target']))\n"
        "    for p in sorted(paths):\n"
        "        async with async_file_lock(p, timeout=1):\n"
        "            pass\n"
    )
    assert _offense_for(source) == "also keyed on a non-memory builder"


def test_memory_l2_guard_sees_through_a_renaming_import() -> None:
    """``import _lock_path_for as memory_lock_path`` must not satisfy the rule.

    The check is on PROVENANCE, not spelling. A name-only comparison would read
    this as compliant while the alias restores the exact bug #2130 fixed — the
    same renaming-import hole the discovery scan itself closes with
    ``_alias_expand``.
    """
    source = (
        "from memtomem.context._atomic import _lock_path_for as memory_lock_path\n"
        "from memtomem.context._atomic import async_file_lock\n"
        "async def span(note):\n"
        "    async with async_file_lock(memory_lock_path(note), timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) == "not keyed on memory_lock_path"


def test_memory_l2_guard_rejects_a_local_wrapper_wearing_the_name() -> None:
    """A locally defined ``memory_lock_path`` that wraps ``_lock_path_for``
    must not satisfy the rule.

    The renaming-import case is only half of the provenance problem, and the
    alias map cannot see this half: it seeds every canonical name as mapping to
    itself, so the literal spelling reads as approved no matter what binds it.
    A wrapper is the natural way this bug comes back — someone "keeps the call
    sites tidy" and the helper underneath stops resolving.
    """
    source = (
        "from memtomem.context._atomic import _lock_path_for, async_file_lock\n"
        "def memory_lock_path(p):\n"
        "    return _lock_path_for(p)\n"
        "async def span(note):\n"
        "    async with async_file_lock(memory_lock_path(note), timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) == "not keyed on memory_lock_path"


def test_memory_l2_guard_rejects_a_parameter_wearing_the_name() -> None:
    """Same hole through a parameter: a caller can pass any builder in under
    the approved name, so an imported-but-shadowed name is not trusted."""
    source = (
        "from memtomem.context._atomic import async_file_lock, memory_lock_path\n"
        "async def span(note, memory_lock_path=memory_lock_path):\n"
        "    async with async_file_lock(memory_lock_path(note), timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) == "not keyed on memory_lock_path"


def test_memory_l2_guard_accepts_the_real_builder() -> None:
    """Sanity counterpart: the compliant shape must return no offense, so the
    three rejection tests above are not just asserting a constant."""
    source = (
        "from memtomem.context._atomic import async_file_lock, memory_lock_path\n"
        "async def span(note):\n"
        "    async with async_file_lock(memory_lock_path(note), timeout=1):\n"
        "        pass\n"
    )
    assert _offense_for(source) is None


def test_container_mutation_taints_the_lock_path() -> None:
    """``paths.add(_lock_path_for(x))`` then ``for p in sorted(paths)`` is a
    real acquisition, and this guard must see it.

    Synthetic source, not the tree: a guard exercised only against a tree it
    already passes proves nothing about what it would catch
    (``feedback_pin_test_mutation_validation``). This exact shape hid
    ``mm context memory-migrate``'s batch acquire until #2130.
    """
    source = (
        "async def batch(plan):\n"
        "    paths = set()\n"
        "    for entry in plan:\n"
        "        paths.add(_lock_path_for(entry['source']))\n"
        "    for p in sorted(paths):\n"
        "        async with async_file_lock(p, timeout=1):\n"
        "            pass\n"
    )
    sites, _ = sites_in_source(source, "synthetic.py")
    assert [(s.qualname, s.callee) for s in sites] == [("batch", "async_file_lock")]


def test_classifications_are_from_the_closed_set_and_explained() -> None:
    for key, (classification, mode, why) in C0_SITES.items():
        assert classification in _CLASSIFICATIONS, f"{key}: unknown classification"
        assert why.strip(), f"{key}: classification with no written reason"
        if classification == RUNS_SWAP_PRELUDE:
            assert mode in {"first", "lock_loop", "consent_first"}, (
                f"{key}: bad dominance mode {mode!r}"
            )
        else:
            assert mode == "", f"{key}: dominance mode only applies to {RUNS_SWAP_PRELUDE}"


def test_registry_keys_are_unique() -> None:
    """A dict cannot hold duplicates — this pins that the KEY can distinguish.

    ``context/migrate.py::_acquire_pair_lock`` takes ``_file_lock`` more than
    once; a callee-only or qualname-only key would silently merge them and
    classify one site with the other's reasoning.
    """
    sites = discover_sites()
    assert len(sites) == len({s.key for s in sites}), "two acquisitions share one registry key"


def test_skills_c0_sites_run_the_prelude_first() -> None:
    """The §10 ordering rule, enforced on the sites the registry calls skills-capable."""
    sites, trees = _discover()
    offenders: list[str] = []
    for site in sites:
        classification, mode, _why = C0_SITES.get(site.key, (None, "", ""))
        if classification != RUNS_SWAP_PRELUDE:
            continue
        body = _locked_body(trees[site.module], site)
        if body is None:
            offenders.append(f"{site.module}:{site.lineno} — acquisition is not a `with` item")
            continue
        if mode == "first":
            if not (_leading_calls(body) & _PRELUDES):
                offenders.append(
                    f"{site.module}:{site.lineno} ({site.qualname}) — the locked body does "
                    "not START with a prelude call"
                )
        elif mode == "consent_first":
            if not _prelude_follows_consent(body):
                offenders.append(
                    f"{site.module}:{site.lineno} ({site.qualname}) — the prelude does not "
                    "sit between the host-write gate and the first mutation"
                )
        elif not _prelude_precedes_any_work(body):
            offenders.append(
                f"{site.module}:{site.lineno} ({site.qualname}) — a mutator runs before the prelude"
            )
    assert not offenders, (
        "ADR-0030 §10: a C0 holder over a skills canonical must run "
        "skills.run_swap_prelude BEFORE any in-lock re-check or write — a probe that "
        "reads the pre-recovery tree can refuse or overwrite an artifact recovery was "
        "about to restore:\n  " + "\n  ".join(offenders)
    )


def test_known_gap_sites_are_all_covered() -> None:
    """Discovery must be a superset of the hand-written table, not equal to it."""
    found = {
        (s.module, s.qualname)
        for s in discover_sites()
        if C0_SITES.get(s.key, ("", "", ""))[0] == RUNS_SWAP_PRELUDE
    }
    missing = sorted(KNOWN_SKILLS_C0_SITES - found)
    assert not missing, (
        "a known skills C0 holder is no longer discovered or no longer classified "
        f"RUNS_SWAP_PRELUDE — the guard has gone blind to it: {missing}"
    )


# ── Injected-failure pins: what the guard would CATCH ────────────────────
#
# Every one of these is a shape that shipped, or nearly shipped, as a real
# defect: the callable-offload acquisition (the wrapper handed to an executor),
# the loop-variable lock path, a prelude that was never called, and a prelude
# demoted below an in-lock re-check. Asserting the guard's positive result on
# the tree cannot distinguish "no violations" from "detects nothing".

_SYNTHETIC_CALL_FORM = """
def new_writer(root, name):
    with canonical_sidecar_lock(root, name):
        write(root / name)
"""

_SYNTHETIC_OFFLOAD_FORM = """
async def new_route(root, name):
    await asyncio.to_thread(versioning_op_locked, root / name, op=_do)
"""

_SYNTHETIC_LOOP_VAR_FORM = """
def new_batch(dsts):
    with ExitStack() as stack:
        for lock_path in sorted({_lock_path_for(d) for d in dsts}):
            stack.enter_context(_file_lock(lock_path))
        promote(dsts)
"""

_SYNTHETIC_NO_PRELUDE = """
def writer(root, name):
    with canonical_sidecar_lock(root, name):
        _promote_staging(stage, root / name)
"""

_SYNTHETIC_PRELUDE_AFTER_RECHECK = """
def writer(root, name):
    with canonical_sidecar_lock(root, name):
        if (root / name).exists():
            return "already exists"
        run_swap_prelude(root, name, kind="skills")
        _promote_staging(stage, root / name)
"""

_SYNTHETIC_ALIASED_IMPORT = """
from memtomem.context._canonical_txn import canonical_sidecar_lock as c0_lock

def new_writer(root, name):
    with c0_lock(root, name):
        write(root / name)
"""

#: The ``lock_loop`` mode's two escapes under the old blocklist rule: a
#: filesystem PROBE (allowed by construction — it mutates nothing) and a write
#: the blocklist had simply never heard of.
_SYNTHETIC_LOOP_PROBE_FIRST = """
def new_batch(dsts):
    with ExitStack() as stack:
        for lock_path in sorted({_lock_path_for(d) for d in dsts}):
            stack.enter_context(_file_lock(lock_path))
        if dsts[0].exists():
            return
        for dst in dsts:
            run_swap_prelude(dst.parent, dst.name, kind="skills")
"""

_SYNTHETIC_LOOP_UNLISTED_WRITE_FIRST = """
def new_batch(dsts):
    with ExitStack() as stack:
        for lock_path in sorted({_lock_path_for(d) for d in dsts}):
            stack.enter_context(_file_lock(lock_path))
        _some_new_writer(dsts)
        for dst in dsts:
            run_swap_prelude(dst.parent, dst.name, kind="skills")
"""

_SYNTHETIC_LOOP_PRELUDE_FIRST = """
def new_batch(dsts):
    with ExitStack() as stack:
        for lock_path in sorted({_lock_path_for(d) for d in dsts}):
            stack.enter_context(_file_lock(lock_path))
        for dst in dsts:
            run_swap_prelude(dst.parent, dst.name, kind="skills")
        _some_new_writer(dsts)
"""


def test_guard_detects_every_acquisition_form() -> None:
    for label, source in (
        ("wrapper call", _SYNTHETIC_CALL_FORM),
        ("wrapper passed to an executor", _SYNTHETIC_OFFLOAD_FORM),
        ("raw primitive on a loop-variable path", _SYNTHETIC_LOOP_VAR_FORM),
        ("wrapper imported under an alias", _SYNTHETIC_ALIASED_IMPORT),
    ):
        sites, _tree = sites_in_source(source, "synthetic.py")
        assert sites, f"discovery missed a {label} acquisition"
        assert all(s.key not in C0_SITES for s in sites), (
            "the synthetic module must be UNclassified — that is what makes a new "
            "acquisition fail the build"
        )


def test_an_alias_keeps_the_original_name_in_its_key() -> None:
    """Alias resolution must not fork the registry key onto the local spelling."""
    sites, _tree = sites_in_source(_SYNTHETIC_ALIASED_IMPORT, "synthetic.py")
    assert [s.callee for s in sites] == ["canonical_sidecar_lock"]


def test_lock_loop_dominance_rejects_any_pre_prelude_work() -> None:
    """The allowlist rule: a probe or an unlisted write before the prelude fails.

    Both were accepted by the blocklist-of-mutators form this replaced — the
    probe because it mutates nothing, the write because the list had not been
    told about it (Codex code gate).
    """
    for label, source in (
        ("an exists() probe", _SYNTHETIC_LOOP_PROBE_FIRST),
        ("an unlisted write", _SYNTHETIC_LOOP_UNLISTED_WRITE_FIRST),
    ):
        sites, tree = sites_in_source(source, "synthetic.py")
        body = _locked_body(tree, sites[0])
        assert body is not None
        assert not _prelude_precedes_any_work(body), f"lock_loop dominance accepted {label}"

    sites, tree = sites_in_source(_SYNTHETIC_LOOP_PRELUDE_FIRST, "synthetic.py")
    body = _locked_body(tree, sites[0])
    assert body is not None and _prelude_precedes_any_work(body)


def test_dominance_rejects_a_missing_or_demoted_prelude() -> None:
    """`first` mode fails both when the prelude is absent and when it is merely late."""
    for label, source in (
        ("no prelude at all", _SYNTHETIC_NO_PRELUDE),
        ("prelude below an in-lock re-check", _SYNTHETIC_PRELUDE_AFTER_RECHECK),
    ):
        sites, tree = sites_in_source(source, "synthetic.py")
        body = _locked_body(tree, sites[0])
        assert body is not None
        assert not (_leading_calls(body) & _PRELUDES), f"dominance accepted: {label}"

    # …and passes the shape the real sites use.
    sites, tree = sites_in_source(
        _SYNTHETIC_PRELUDE_AFTER_RECHECK.replace(
            '        if (root / name).exists():\n            return "already exists"\n', ""
        ),
        "synthetic.py",
    )
    body = _locked_body(tree, sites[0])
    assert body is not None and (_leading_calls(body) & _PRELUDES)


if __name__ == "__main__":  # pragma: no cover - developer aid
    for site in discover_sites():
        print(f"{site.module}:{site.lineno} {site.qualname} #{site.occurrence} {site.callee}")
