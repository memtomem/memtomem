"""Tests for mem_do meta-tool and tool_registry."""

import inspect
import json

import pytest
from pydantic import ValidationError

from memtomem.server.tool_registry import ACTIONS
from memtomem.server.tools import meta
from memtomem.server.tools.meta import (
    _ALIASES,
    _CATEGORY_SEE_ALSO,
    _RETIRED_CATEGORIES,
    _help,
    _normalize,
    mem_do,
    resolve_action,
)
from memtomem.server.tools.status_config import mem_version


class TestToolRegistry:
    def test_actions_registered(self):
        """All non-core tools should be registered."""
        assert len(ACTIONS) >= 50

    def test_all_categories_present(self):
        categories = {info.category for info in ACTIONS.values()}
        expected = {
            "collections",
            "coverage",
            "crud",
            "namespace",
            "tags",
            "verification",
            "sessions",
            "scratch",
            "relations",
            "analytics",
            "maintenance",
            "policy",
            "entity",
            "multi_agent",
            "importers",
            "procedures",
            "admin",
            "data",
            "context",
            "search",
            "schedule",
            "pinned",
            "formation",
            "decisions",
        }
        assert categories == expected

    def test_action_has_description(self):
        for name, info in ACTIONS.items():
            assert info.description, f"Action '{name}' missing description"

    def test_action_fn_is_callable(self):
        for name, info in ACTIONS.items():
            assert callable(info.fn), f"Action '{name}' fn is not callable"

    def test_idempotency_key_param_documented(self):
        """The idempotency_key param (issue #1573) surfaces in mem_do detail
        for the @register-ed write tools — the registry parses per-param docs
        from the Args: docstring, so a missing/undocumented param would drop
        it from the meta-tool help."""
        for name in ("batch_add", "agent_share"):
            info = ACTIONS.get(name)
            assert info is not None, f"expected '{name}' registered"
            doc = info.param_docs.get("idempotency_key")
            assert doc, f"'{name}' missing idempotency_key param doc"

    def test_no_core_tools_registered(self):
        """Core tools should NOT be in the registry."""
        core_names = {"search", "add", "index", "recall", "status", "stats", "list", "read"}
        for name in core_names:
            assert name not in ACTIONS, f"Core tool '{name}' should not be in ACTIONS"


class TestHelpCatalog:
    def test_full_catalog(self):
        result = _help()
        assert "Available Actions" in result
        assert "sessions" in result
        assert "analytics" in result

    def test_category_detail(self):
        result = _help(category="sessions")
        assert "session_start" in result
        assert "session_end" in result
        assert "session_list" in result

    def test_unknown_category(self):
        result = _help(category="nonexistent")
        prefix = "Unknown category 'nonexistent'. Available: "
        assert result.startswith(prefix)
        live = sorted({info.category for info in ACTIONS.values()})
        assert result.removeprefix(prefix).split(", ") == live

    def test_params_shown_in_detail(self):
        result = _help(category="crud")
        assert "chunk_id" in result or "new_content" in result


class TestMemDoRouting:
    def test_help_action(self):
        """help action should return catalog (sync call to _help)."""
        result = _help()
        assert len(result) > 100

    @pytest.mark.parametrize("bad", ["false", "true", "yes", 0, 1, None])
    async def test_all_registered_booleans_are_literal_only_via_mem_do(self, bad):
        result = await mem_do("reset", params={"confirm": bad})
        assert result.startswith("error:")
        assert "confirm must be a literal boolean" in result

    def test_registered_boolean_annotations_are_strict_for_direct_mcp(self):
        """The registry hardens FastMCP's direct path, not only mem_do."""
        from mcp.server.mcpserver.utilities.func_metadata import func_metadata

        model = func_metadata(ACTIONS["reset"].fn).arg_model
        for bad in ("false", "true", "yes", 0, 1, None):
            with pytest.raises(ValidationError):
                model.model_validate({"confirm": bad})
        for good in (False, True):
            assert model.model_validate({"confirm": good}).confirm is good


class TestAliasInvariants:
    """Guards for the ``_ALIASES`` map (ADR-0022 PR2 review)."""

    def test_no_alias_shadows_a_registered_action(self):
        """An alias key MUST NOT equal a real action name.

        ``resolve_action`` checks registered actions before aliases, so such an
        alias would be dead, and before that order it HIJACKED the action: a
        "version" alias for ``context_version`` once made ``mem_version`` (the
        memtomem-stm protocol-negotiation action) unreachable. Keeping the two
        key sets disjoint means neither order can matter.
        """
        collisions = sorted(set(_ALIASES) & set(ACTIONS))
        assert not collisions, f"alias keys shadow real actions: {collisions}"

    def test_every_alias_target_is_a_real_action(self):
        """Each alias must resolve to an action that actually exists."""
        dangling = sorted(t for t in _ALIASES.values() if t not in ACTIONS)
        assert not dangling, f"aliases point at non-existent actions: {dangling}"


class TestMemDoProtocolNegotiation:
    """``mem_do('version')`` must reach ``mem_version``, not a context tool.

    Pins the contract memtomem-stm depends on. The existing ``TestMemVersion``
    only calls ``mem_version()`` directly, so it stayed green when a "version"
    alias hijacked the ``mem_do`` route — this exercises the route end-to-end.
    """

    async def test_mem_do_version_returns_protocol_json(self):
        result = await mem_do("version")
        parsed = json.loads(result)
        assert "version" in parsed and "capabilities" in parsed


class TestScheduleActions:
    """P2 Phase A: schedule_register/list/run_now/delete via mem_do registry."""

    def test_schedule_actions_registered(self):
        for name in ("schedule_register", "schedule_list", "schedule_run_now", "schedule_delete"):
            assert name in ACTIONS, f"{name} missing from ACTIONS"
            assert ACTIONS[name].category == "schedule"

    def test_schedule_register_param_shape(self):
        info = ACTIONS["schedule_register"]
        # The plumbing-level contract: callers must provide cron + job_kind
        # by keyword, params is optional. Pin so Phase B doesn't silently
        # drop cron= when the spec= field is added.
        assert "cron" in info.params
        assert "job_kind" in info.params
        assert "params" in info.params


class TestContextSurfacePosture:
    """#1510: context install/update and the projects registry are intentionally
    CLI + dev-tier-web only, with NO ``mem_context_*`` MCP verb (ADR-0008
    "Surface coverage" section).

    The web routes exist (``context_mutations.install_asset``/``update_asset``,
    ``context_projects.{add,delete,update}_known_project`` — see
    ``test_web_invariants_registry.py``); the CLI verbs exist
    (``mm context install|update|projects``). Only the MCP surface omits them.
    This pins both the exact registered-context action set and the deliberate
    absence, so adding a verb later must consciously flip this test rather than
    slip in unnoticed."""

    # The 2 @register("context") actions: both read. No context write is on
    # MCP (test_context_writes_off_mcp.py pins the removed names).
    _EXPECTED_CONTEXT_ACTIONS = frozenset({"context_detect", "context_diff"})

    def test_registered_context_actions_are_exactly_the_expected_set(self):
        registered = {name for name, info in ACTIONS.items() if info.category == "context"}
        assert registered == self._EXPECTED_CONTEXT_ACTIONS

    def test_no_install_update_or_projects_mcp_verb(self):
        """The posture pin: these three surfaces write into a project tree or
        mutate cross-project enrollment, so they stay CLI/web-only. If you are
        adding one, update _EXPECTED_CONTEXT_ACTIONS, ADR-0008, and
        docs/guides/reference.md in the same change — and replicate the
        sync-eligibility gate (today a web-route-layer check) at the MCP
        boundary."""
        forbidden = {
            name
            for name in ACTIONS
            if name.startswith(("context_install", "context_update", "context_projects"))
        }
        assert forbidden == set(), (
            f"unexpected CLI/web-only context verb(s) exposed on MCP: {sorted(forbidden)}"
        )


class TestMemVersion:
    """Tests for mem_version (mem_do action='version')."""

    def test_version_registered(self):
        """version action should be in the ACTIONS registry."""
        assert "version" in ACTIONS
        assert ACTIONS["version"].category == "admin"

    async def test_version_returns_valid_json(self):
        result = await mem_version()
        parsed = json.loads(result)
        assert "version" in parsed
        assert "capabilities" in parsed

    async def test_version_matches_package(self):
        from memtomem import __version__

        result = await mem_version()
        parsed = json.loads(result)
        assert parsed["version"] == __version__

    async def test_capabilities_search_formats(self):
        result = await mem_version()
        parsed = json.loads(result)
        formats = parsed["capabilities"]["search_formats"]
        assert "compact" in formats
        assert "verbose" in formats
        assert "structured" in formats

    async def test_capabilities_stm_bridge(self):
        parsed = json.loads(await mem_version())
        capabilities = parsed["capabilities"]
        assert capabilities["context_compose"] == {"schema_version": 4}
        assert capabilities["candidate_propose"] == {"schema_version": 1}
        assert "context_compose" in ACTIONS
        assert "candidate_propose" in ACTIONS

    async def test_capabilities_hermes_provider(self):
        # The memtomem-memory Hermes provider sends ``namespace="!system"`` and
        # ``deadline_ms`` only when these keys say the server understands them,
        # and mirrors writes only when ``hermes_mirror`` is advertised.
        capabilities = json.loads(await mem_version())["capabilities"]
        assert capabilities["hermes_mirror"] == {"schema_version": 1}
        assert capabilities["search_deadline_ms"] is True
        assert capabilities["namespace_selectors"] == ["!system"]
        assert "hermes_mirror_apply" in ACTIONS

    async def test_runtime_profile_is_additive_and_secret_free(self, monkeypatch, tmp_path):
        from memtomem import config as config_mod

        monkeypatch.setattr(config_mod, "_override_path", lambda: tmp_path / "config.json")
        monkeypatch.setattr(config_mod, "_config_d_path", lambda: tmp_path / "config.d")
        for key in (
            "MEMTOMEM_SEARCH__ENABLE_BM25",
            "MEMTOMEM_SEARCH__ENABLE_DENSE",
            "MEMTOMEM_SEARCH__TOKENIZER",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("MEMTOMEM_EMBEDDING__API_KEY", "do-not-leak")
        parsed = json.loads(await mem_version())
        assert parsed["capabilities"]["runtime_profile"] == {"schema_version": 1}
        profile = parsed["runtime_profile"]
        assert profile["schema_version"] == 1
        assert profile["config_state"] == "ok"
        assert profile["search"]["configured_mode"] in {
            "hybrid",
            "bm25_only",
            "dense_only",
            "disabled",
        }
        assert profile["search"]["effective_mode"] in {
            "hybrid",
            "bm25_only",
            "dense_only",
            "disabled",
        }
        assert "do-not-leak" not in json.dumps(parsed)

    @pytest.mark.parametrize(
        "search",
        [
            {"rrf_k": 60, "rrf_weights": [1.0, 1.0], "bm25_candidates": 50, "dense_candidates": 50},
            {
                "rrf_k": 100,
                "rrf_weights": [0.5, 0.5],
                "bm25_candidates": 20,
                "dense_candidates": 80,
            },
        ],
    )
    async def test_runtime_profile_fusion_config_is_passive(self, monkeypatch, tmp_path, search):
        from memtomem import config as config_mod
        from memtomem.server.tools import status_config

        config_file = tmp_path / "config.json"
        config_file.write_text(json.dumps({"search": search}))
        before = config_file.read_bytes()
        monkeypatch.setattr(config_mod, "_override_path", lambda: config_file)
        monkeypatch.setattr(config_mod, "_config_d_path", lambda: tmp_path / "config.d")

        async def forbidden(*args, **kwargs):
            pytest.fail("version must not initialize storage or models")

        monkeypatch.setattr(status_config, "_get_app_initialized", forbidden)
        parsed = json.loads(await mem_version())
        assert parsed["capabilities"]["runtime_profile"] == {"schema_version": 1}
        assert {key: parsed["runtime_profile"]["search"][key] for key in search} == search
        assert config_file.read_bytes() == before
        assert sorted(p.name for p in tmp_path.iterdir()) == ["config.json"]

    async def test_runtime_profile_reports_onnx_dependency_gap(self, monkeypatch, tmp_path):
        from memtomem import config as config_mod
        from memtomem.server.tools import status_config

        monkeypatch.setattr(config_mod, "_override_path", lambda: tmp_path / "config.json")
        monkeypatch.setattr(config_mod, "_config_d_path", lambda: tmp_path / "config.d")
        for key in (
            "MEMTOMEM_SEARCH__ENABLE_BM25",
            "MEMTOMEM_SEARCH__ENABLE_DENSE",
            "MEMTOMEM_SEARCH__TOKENIZER",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("MEMTOMEM_EMBEDDING__PROVIDER", "onnx")
        monkeypatch.setenv("MEMTOMEM_EMBEDDING__MODEL", "bge-m3")
        monkeypatch.setenv("MEMTOMEM_EMBEDDING__DIMENSION", "1024")
        original = status_config._dependency_state
        monkeypatch.setattr(
            status_config,
            "_dependency_state",
            lambda module, distribution=None: (
                {"available": False, "version": None}
                if module == "fastembed"
                else original(module, distribution)
            ),
        )
        profile = json.loads(await mem_version())["runtime_profile"]
        assert profile["search"]["configured_mode"] == "hybrid"
        assert profile["search"]["effective_mode"] == "bm25_only"
        assert profile["missing_extras"] == ["onnx"]


class TestMemDoErrorScoping:
    """``mem_do``'s ``ValueError`` guard covers parameter validation only.

    Widening it over ``await info.fn(...)`` rewrote every ``ValueError`` a tool
    body raises for its own reasons — range checks, timestamp parsing, reviewer
    validation — into a caller-input string, hiding the failure from
    ``@tool_handler`` and making an internal fault indistinguishable from a bad
    parameter.
    """

    async def test_a_tool_body_valueerror_is_not_rewritten_as_a_param_error(
        self, monkeypatch
    ) -> None:
        import dataclasses

        async def _boom(ctx=None):
            raise ValueError("limit must be between 1 and 200")

        info = dataclasses.replace(ACTIONS["reset"], fn=_boom)
        monkeypatch.setitem(ACTIONS, "reset", info)

        result = await mem_do("reset", params={})
        # Reaches ``@tool_handler``'s error surface, not the parameter-guard
        # string the validation branch returns.
        assert not result.startswith("error: limit must be")
        assert "limit must be between 1 and 200" in result

    async def test_parameter_validation_still_returns_the_error_string(self) -> None:
        result = await mem_do("reset", params={"confirm": "true"})
        assert result.startswith("error:")

    async def test_unknown_parameter_keeps_the_action_specific_help_hint(self) -> None:
        """``validate_action_params`` ends in ``Signature.bind``, which reports
        an unknown or missing parameter as a ``TypeError``. Narrowing the guard
        to ``ValueError`` alone dropped those out of the invalid-parameter
        response and into the generic handler."""
        result = await mem_do("reset", params={"no_such_param": 1})

        assert "invalid parameter for action 'reset'" in result
        assert "no_such_param" in result
        assert result.endswith(
            'Use action=\'help\' with params={"action": "reset"} for its parameters.'
        )


class TestActionHelpIsAdvertised:
    """``help`` with ``params={"action": ...}`` returns one action (a few hundred
    characters) where the category form can return close to 4,000. Every place
    that points a caller at help offers the action form."""

    def test_catalog_footer_names_the_action_form(self):
        assert _help().splitlines()[-1] == (
            'Use params={"action": "<name>"} for one action\'s parameters, '
            'or params={"category": "<name>"} for a whole category.'
        )

    def test_mem_do_description_names_the_action_form(self):
        assert 'params={"action": "<name>"}' in (mem_do.__doc__ or "")

    async def test_help_for_one_action(self):
        result = await mem_do("help", params={"action": "dedup_scan"})
        lines = result.splitlines()
        assert lines[0] == "## dedup_scan (category: maintenance)"
        rows = [line for line in lines if line.startswith("  - ")]
        assert [row[4:].split(":", 1)[0] for row in rows] == list(ACTIONS["dedup_scan"].params)
        assert rows[0] == (
            f"  - threshold: float = 0.92 — {ACTIONS['dedup_scan'].param_docs['threshold']}"
        )
        assert "**consolidate**" not in result

    @pytest.mark.parametrize(
        ("sent", "canonical"),
        [
            ("Tags", "tags"),
            (" tags ", "tags"),
            ("Multi-Agent", "multi_agent"),
            (" CONTEXT", "context"),
        ],
    )
    async def test_a_category_selector_is_matched_like_an_action_name(self, sent, canonical):
        """The same spelling rules as an action name (#3861): the page is the
        canonical category's page, heading included."""
        text = await mem_do("help", params={"category": sent})
        assert text == await mem_do("help", params={"category": canonical})
        assert text.startswith(f"## {canonical} (")

    async def test_an_unknown_category_is_echoed_as_sent(self):
        text = await mem_do("help", params={"category": " No-Such "})
        assert text.startswith("Unknown category ' No-Such '. Available: ")

    async def test_action_selector_wins_over_category(self):
        both = await mem_do("help", params={"action": "dedup_scan", "category": "sessions"})
        assert both == await mem_do("help", params={"action": "dedup_scan"})

    @pytest.mark.parametrize("key", ["action", "category"])
    async def test_a_null_selector_means_omitted(self, key):
        """MCP clients commonly send ``null`` for an optional field they did not
        fill, so ``null`` is the absence of a selector, not a wrong type."""
        assert await mem_do("help", params={key: None}) == _help()

    async def test_help_for_an_alias_resolves_it(self):
        result = await mem_do("help", params={"action": "orphans"})
        assert result.splitlines()[0] == "## cleanup_orphans (category: maintenance)"

    async def test_help_for_an_unknown_action_suggests_similar_ones(self):
        result = await mem_do("help", params={"action": "dedup"})
        assert result == (
            "Unknown action 'dedup'. Did you mean: dedup_merge, dedup_remove, dedup_scan? "
            "Use action='help' to list all."
        )

    async def test_help_refuses_a_misspelled_key_instead_of_listing_everything(self):
        result = await mem_do("help", params={"acton": "dedup_scan"})
        assert result == (
            "Error: help takes only 'action' or 'category', not acton. "
            "Use action='help' to list all."
        )

    @pytest.mark.parametrize("key", ["action", "category"])
    async def test_help_refuses_a_non_string_selector(self, key):
        result = await mem_do("help", params={key: ["dedup_scan"]})
        assert result == f"Error: help '{key}' must be a string. Use action='help' to list all."


class TestActionResolution:
    """Dispatch and ``help`` share ``resolve_action``: a name that runs is a name
    whose help can be read, and an unknown name says why it is unknown."""

    @pytest.mark.parametrize(
        ("given", "resolved"),
        [
            ("tag_list", "tag_list"),
            ("TAG_LIST", "tag_list"),
            ("tag-list", "tag_list"),
            (" tag_list ", "tag_list"),
            ("mem_tag_list", "tag_list"),
            ("Health", "eval"),
            ("namespace_get", "ns_get"),
            ("namespace_update", "ns_update"),
        ],
    )
    def test_spellings_of_one_name_resolve(self, given, resolved):
        assert resolve_action(given) == resolved

    @pytest.mark.parametrize("given", ["mem_health", "mem_namespace_get", "mem_orphans"])
    def test_a_mem_prefix_never_reaches_an_alias(self, given):
        """``mem_<x>`` is the tool an action registers; an alias has none."""
        assert resolve_action(given) is None

    @pytest.mark.parametrize("given", ["TAG-LIST", "mem_tag_list"])
    async def test_dispatch_and_help_agree(self, given, monkeypatch):
        import dataclasses

        async def _stub(ctx=None):
            return "tag_list ran"

        monkeypatch.setitem(ACTIONS, "tag_list", dataclasses.replace(ACTIONS["tag_list"], fn=_stub))
        assert await mem_do(given) == "tag_list ran"
        help_text = await mem_do("help", params={"action": given})
        assert help_text.splitlines()[0] == "## tag_list (category: tags)"

    async def test_help_spelled_differently_is_still_help(self):
        assert await mem_do(" HELP ") == _help()

    @pytest.mark.parametrize(
        ("given", "hint"),
        [
            (
                "recall",
                " mem_recall is a core tool: call it directly, not through mem_do.",
            ),
            (
                "tags",
                " 'tags' is a category: use action='help' with "
                'params={"category": "tags"} to see its actions.',
            ),
            (
                "search",
                " mem_search is a core tool: call it directly, not through mem_do."
                " 'search' is a category: use action='help' with "
                'params={"category": "search"} to see its actions.',
            ),
            ("tag", " Did you mean: tag_delete, tag_list, tag_merge?"),
            ("dedup", " Did you mean: dedup_merge, dedup_remove, dedup_scan?"),
            ("watcdog", " Did you mean: watchdog?"),
            ("forget", ""),
        ],
    )
    async def test_unknown_action_says_why(self, given, hint):
        assert await mem_do(given) == (
            f"Error: unknown action '{given}'.{hint} Use action='help' to list all."
        )
        assert await mem_do("help", params={"action": given}) == (
            f"Unknown action '{given}'.{hint} Use action='help' to list all."
        )

    async def test_mem_do_is_not_told_to_call_itself(self):
        assert "core tool" not in await mem_do("mem_do")

    def test_every_registered_name_is_already_in_resolved_form(self):
        """Resolution normalises the caller's spelling and may drop ``mem_``, so
        a registered action or alias key must be its own normal form: otherwise
        two keys could become one route, or a key could be unreachable. ``help``
        is answered before resolution, so a key by that name would never run."""
        names = list(ACTIONS) + list(_ALIASES)
        assert [n for n in names if _normalize(n) != n] == []
        assert [n for n in names if n.startswith("mem_")] == []
        assert "help" not in names
        assert len(set(names)) == len(names)

    async def test_a_bare_prefix_suggests_nothing(self):
        assert await mem_do(" MEM- ") == (
            "Error: unknown action ' MEM- '. Use action='help' to list all."
        )

    async def test_an_oversized_name_is_refused_before_any_work(self, monkeypatch):
        """Normalising, matching and echoing a name all scale with its length;
        a 10 MB name took ~5 s and ~375 MB before this limit."""

        def _fail(*args, **kwargs):
            raise AssertionError("an oversized name reached resolution")

        monkeypatch.setattr(meta, "resolve_action", _fail)
        monkeypatch.setattr(meta, "_unknown_action_hint", _fail)
        name = "Q-" * 5_000_000
        refusal = "(name is 10000000 characters; registered names are at most 64)."
        assert await mem_do(name) == (
            f"Error: unknown action {refusal} Use action='help' to list all."
        )
        assert await mem_do("help", params={"action": name}) == (
            f"Unknown action {refusal} Use action='help' to list all."
        )

    async def test_a_name_at_the_limit_is_still_resolved(self):
        name = "x" * meta._MAX_NAME_LEN
        assert await mem_do(name) == (
            f"Error: unknown action '{name}'. Use action='help' to list all."
        )

    def test_every_registered_name_fits_the_limit(self):
        assert max(len(n) for n in (*ACTIONS, *_ALIASES)) <= meta._MAX_NAME_LEN

    async def test_a_category_over_the_limit_is_refused_without_echoing_it(self):
        """The same limit as an action name (#3870), so an unknown category of
        any length does not come back whole."""
        name = "x" * (meta._MAX_NAME_LEN + 1)
        assert await mem_do("help", params={"category": name}) == (
            f"Unknown category (name is {len(name)} characters; registered names are at most "
            f"{meta._MAX_NAME_LEN}). Use action='help' to list all."
        )
        padded = " " * (meta._MAX_NAME_LEN + 1 - len("tags")) + "tags"
        assert (await mem_do("help", params={"category": padded})).startswith(
            f"Unknown category (name is {meta._MAX_NAME_LEN + 1} characters;"
        )

    async def test_a_category_at_the_limit_is_still_matched(self):
        name = "x" * meta._MAX_NAME_LEN
        assert (await mem_do("help", params={"category": name})).startswith(
            f"Unknown category '{name}'. Available: "
        )
        padded = " " * (meta._MAX_NAME_LEN - len("tags")) + "tags"
        assert (await mem_do("help", params={"category": padded})).startswith("## tags (")

    def test_every_category_name_fits_the_limit(self):
        names = {info.category for info in ACTIONS.values()} | set(_RETIRED_CATEGORIES)
        assert max(len(n) for n in names) <= meta._MAX_NAME_LEN


class TestParameterNamesAreBounded:
    """An unknown parameter name is echoed only within ``_MAX_NAME_LEN``, and help
    lists at most ``_MAX_LISTED_NAMES`` of them (#3871)."""

    _HELP = "Error: help takes only 'action' or 'category', not "
    _LIST_ALL = " Use action='help' to list all."

    @staticmethod
    def _dispatch_refusal(length: int) -> str:
        return (
            "Error: invalid parameter for action 'tag_list' — a parameter name is "
            f"{length} characters; registered names are at most {meta._MAX_NAME_LEN}. "
            'Use action=\'help\' with params={"action": "tag_list"} for its parameters.'
        )

    async def test_help_describes_a_key_over_the_limit_by_its_length(self):
        name = "k" * (meta._MAX_NAME_LEN + 1)
        assert await mem_do("help", params={name: 1}) == (
            f"{self._HELP}<a name of {len(name)} characters>.{self._LIST_ALL}"
        )

    async def test_help_lists_a_key_at_the_limit_as_sent(self):
        name = "k" * meta._MAX_NAME_LEN
        assert await mem_do("help", params={name: 1}) == f"{self._HELP}{name}.{self._LIST_ALL}"

    async def test_help_lists_at_most_five_unknown_keys(self):
        keys = {f"k{i:02d}": 1 for i in reversed(range(20))}
        assert await mem_do("help", params=keys) == (
            f"{self._HELP}k00, k01, k02, k03, k04 and 15 more.{self._LIST_ALL}"
        )

    async def test_help_lists_exactly_five_unknown_keys_whole(self):
        keys = dict.fromkeys(["e", "d", "c", "b", "a"], 1)
        assert await mem_do("help", params=keys) == f"{self._HELP}a, b, c, d, e.{self._LIST_ALL}"

    async def test_help_mixes_short_keys_with_an_oversized_one(self):
        """A long key hides itself, not the ordinary typos beside it (#3901): a
        single placeholder for the whole list, or a list that stops at the first
        long key, would read as if the short keys were long too. Inserted out of
        order, so the reply also pins that every key is sorted before it is
        described."""
        long_name = "k" * (meta._MAX_NAME_LEN + 1)
        assert await mem_do("help", params={"zeta": 1, "acton": 1, long_name: 1}) == (
            f"{self._HELP}acton, <a name of {len(long_name)} characters>, zeta.{self._LIST_ALL}"
        )

    async def test_dispatch_refuses_a_key_over_the_limit_without_echoing_it(self):
        name = "z" * (meta._MAX_NAME_LEN + 1)
        assert await mem_do("tag_list", params={name: 1}) == self._dispatch_refusal(len(name))

    async def test_dispatch_reports_the_longest_key_wherever_it_is(self):
        """Not the first oversized key, and not the first unexpected one."""
        params = {"a": 1, "b" * 65: 1, "c" * 90: 1}
        assert await mem_do("tag_list", params=params) == self._dispatch_refusal(90)

    async def test_dispatch_binds_a_key_at_the_limit_as_before(self):
        name = "z" * meta._MAX_NAME_LEN
        assert await mem_do("tag_list", params={name: 1}) == (
            "Error: invalid parameter for action 'tag_list' — got an unexpected keyword "
            f"argument '{name}'. "
            'Use action=\'help\' with params={"action": "tag_list"} for its parameters.'
        )

    async def test_dispatch_leaves_a_non_string_key_to_binding(self):
        """Only a string key is measured; MCP sends no other kind, but a
        direct caller keeps the binding error it had."""
        assert await mem_do("tag_list", params={1: "x"}) == (
            "Error: invalid parameter for action 'tag_list' — keywords must be strings. "
            'Use action=\'help\' with params={"action": "tag_list"} for its parameters.'
        )

    @pytest.mark.parametrize("action", sorted(ACTIONS))
    def test_no_action_takes_a_name_the_length_refusal_would_hide(self, action):
        """Dispatch refuses a key over the limit before binding, which is safe
        only while no action accepts arbitrary keywords or a longer name."""
        parameters = inspect.signature(ACTIONS[action].fn).parameters.values()
        assert not [p.name for p in parameters if p.kind is p.VAR_KEYWORD]
        assert all(len(p.name) <= meta._MAX_NAME_LEN for p in parameters)


def _nested_singleton(depth: int) -> list:
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


class TestParameterValuesAreBounded:
    """The literal-boolean refusal quotes a value only while its repr fits
    ``_MAX_QUOTED_VALUE``; anything longer, and every container, is described
    without its content (#3900)."""

    _REFUSAL = "error: include_shared must be a literal boolean (true/false), got "

    @pytest.mark.parametrize(
        ("value", "shown"),
        [
            ("false", "str 'false'"),
            ("yes", "str 'yes'"),
            (0, "int 0"),
            (1, "int 1"),
            (None, "NoneType None"),
            (1.5, "float 1.5"),
            ("v" * 62, f"str '{'v' * 62}'"),
            ("v" * 63, "str of 63 characters"),
            ("\n" * 32, "str of 32 characters"),
            ("v" * 100_000, "str of 100000 characters"),
            (10**63, f"int {10**63}"),
            (-(10**63), "int too long to quote"),
            (10**69, "int too long to quote"),
            (10**5000, "int too long to quote"),
            ([False], "list of 1 item"),
            (list(range(10_000)), "list of 10000 items"),
            ({f"k{i}": i for i in range(5_000)}, "dict of 5000 items"),
            ([10**5000], "list of 1 item"),
            (_nested_singleton(1_000), "list of 1 item"),
            ({"k": "v" * 10**6}, "dict of 1 item"),
        ],
        ids=lambda v: v[:30] if isinstance(v, str) else type(v).__name__,
    )
    async def test_mem_do_refusal_shows_the_value_within_the_bound(self, value, shown):
        reply = await mem_do("agent_search", params={"include_shared": value})
        assert reply == f"{self._REFUSAL}{shown}"

    def test_a_value_of_any_other_type_is_named_by_its_type_alone(self):
        from memtomem.server.tools._validation import describe_value

        assert describe_value(object()) == "object"

    def test_a_subclass_of_a_builtin_is_named_by_its_type_alone(self):
        """Only exact built-in types are measured or quoted. A subclass, which
        only a direct Python caller can pass, may format or measure itself in
        any way, so none of its methods is called."""
        from memtomem.server.tools._validation import describe_value

        class _RaisingStr(str):
            def __repr__(self) -> str:
                raise AssertionError("repr was computed")

        class _LongFloat(float):
            def __repr__(self) -> str:
                return "f" * 100_000

        class _RaisingList(list):
            def __len__(self) -> int:
                raise AssertionError("len was computed")

        class _LongInt(int):
            def __repr__(self) -> str:
                return "9" * 100_000

        assert describe_value(_RaisingStr("false")) == "_RaisingStr"
        assert describe_value(_RaisingStr("v" * 100)) == "_RaisingStr"
        assert describe_value(_LongFloat(1.5)) == "_LongFloat"
        assert describe_value(_RaisingList([1])) == "_RaisingList"
        assert describe_value(_LongInt(1)) == "_LongInt"

    def test_a_bool_is_quoted_and_a_tuple_counted(self):
        """Neither reaches ``mem_do`` from JSON as an invalid value, but a
        direct caller can pass either."""
        from memtomem.server.tools._validation import describe_value

        assert describe_value(True) == "bool True"
        assert describe_value((1, 2)) == "tuple of 2 items"

    def test_strict_bool_raises_its_own_error_for_a_subclass_whose_repr_raises(self):
        from memtomem.server.tools._validation import strict_bool

        class _RaisingStr(str):
            def __repr__(self) -> str:
                raise AssertionError("repr was computed")

        with pytest.raises(ValueError) as excinfo:
            strict_bool(_RaisingStr("false"), "merge")
        assert str(excinfo.value) == (
            "merge must be a literal boolean (true/false), got _RaisingStr — a stringified "
            "boolean is refused because 'false' would read as true."
        )

    @pytest.mark.parametrize(
        ("value", "shown"),
        [("false", "str 'false'"), ("v" * 100_000, "str of 100000 characters")],
        ids=["short", "long"],
    )
    def test_strict_bool_shows_the_value_within_the_bound(self, value, shown):
        from memtomem.server.tools._validation import strict_bool

        with pytest.raises(ValueError) as excinfo:
            strict_bool(value, "merge")
        assert str(excinfo.value) == (
            f"merge must be a literal boolean (true/false), got {shown} — a stringified "
            "boolean is refused because 'false' would read as true."
        )


class TestToolBodyTypeErrorIsBounded:
    """A ``TypeError`` raised inside a tool body reaches the caller through
    ``_bad_parameter``; its text is cut after 300 characters (#3900)."""

    _HINT = 'Use action=\'help\' with params={"action": "tag_list"} for its parameters.'

    @staticmethod
    async def _dispatch_raising(monkeypatch, text: str) -> str:
        import dataclasses

        async def _boom(ctx=None):
            raise TypeError(text)

        monkeypatch.setitem(ACTIONS, "tag_list", dataclasses.replace(ACTIONS["tag_list"], fn=_boom))
        return await mem_do("tag_list", params={})

    async def test_a_detail_at_the_limit_reads_whole(self, monkeypatch):
        text = "x" * 300
        assert await self._dispatch_raising(monkeypatch, text) == (
            f"Error: invalid parameter for action 'tag_list' — {text}. {self._HINT}"
        )

    @pytest.mark.parametrize("length", [301, 10_000])
    async def test_a_longer_detail_is_cut_and_measured(self, monkeypatch, length):
        # Distinct ends, so a cut that kept the tail would not match.
        text = "a" + "x" * (length - 2) + "z"
        assert await self._dispatch_raising(monkeypatch, text) == (
            f"Error: invalid parameter for action 'tag_list' — {'a' + 'x' * 299}"
            f"… ({length} characters). {self._HINT}"
        )

    async def test_a_binding_error_is_not_cut(self):
        """The cap is on the tool-body path only: a 64-character key of
        zero-width spaces passes the name limit and ``Signature.bind`` quotes it
        as escapes, a reply already bounded by that limit."""
        key = "\u200b" * meta._MAX_NAME_LEN
        assert await mem_do("tag_list", params={key: 1}) == (
            "Error: invalid parameter for action 'tag_list' — got an unexpected keyword "
            f"argument {key!r}. {self._HINT}"
        )


class TestRetiredCategories:
    """``advanced`` and ``ingest`` were split up (#3839); help names where each
    of their actions went instead of answering "Unknown category"."""

    @pytest.mark.parametrize("old", sorted(_RETIRED_CATEGORIES))
    async def test_help_names_every_action_and_where_it_went(self, old):
        text = await mem_do("help", params={"category": old})
        assert text.startswith(f"'{old}' is no longer a category; its actions moved: ")
        for dest, actions in _RETIRED_CATEGORIES[old].items():
            call = f'mem_do(action="help", params={{"category": "{dest}"}})'
            assert f"{', '.join(actions)} in {call}" in text
        assert "<" not in text

    @pytest.mark.parametrize("sent", [" Advanced ", "INGEST"])
    async def test_a_retired_name_is_matched_like_an_action_name(self, sent):
        text = await mem_do("help", params={"category": sent})
        assert text == await mem_do("help", params={"category": _normalize(sent)})
        assert text.startswith(f"'{_normalize(sent)}' is no longer a category")

    @pytest.mark.parametrize(
        ("old", "dest", "action"),
        [
            (old, dest, action)
            for old, moved in _RETIRED_CATEGORIES.items()
            for dest, actions in moved.items()
            for action in actions
        ],
    )
    def test_the_mapping_matches_the_registry(self, old, dest, action):
        assert ACTIONS[action].category == dest

    def test_the_mapping_is_the_planned_split(self):
        """Written out here rather than derived from the mapping, so moving an
        action to the wrong old name or destination fails."""
        assert _RETIRED_CATEGORIES == {
            "advanced": {
                "admin": ["config", "embedding_reset", "reset", "version"],
                "data": ["export", "import"],
                "analytics": ["conflict_check"],
                "maintenance": ["importance_scan"],
            },
            "ingest": {"importers": ["hermes_mirror_apply", "ingest"]},
        }

    def test_no_retired_category_is_live(self):
        live = {info.category for info in ACTIONS.values()}
        assert not live & set(_RETIRED_CATEGORIES)

    async def test_an_unknown_action_named_after_one_is_told_where_it_went(self):
        text = await mem_do("advanced")
        assert text.startswith("Error: unknown action 'advanced'. 'advanced' is no longer")
        assert (
            'importance_scan in mem_do(action="help", params={"category": "maintenance"})' in text
        )

    async def test_ingest_is_still_an_action(self):
        """``ingest`` names both the retired category and a live action: the
        category help redirects, while the action keeps running and its help
        shows the new category."""
        category_help = await mem_do("help", params={"category": "ingest"})
        assert 'in mem_do(action="help", params={"category": "importers"})' in category_help
        action_help = await mem_do("help", params={"action": "ingest"})
        assert action_help.splitlines()[0] == "## ingest (category: importers)"
        assert "  - source: str" in action_help
        dispatched = await mem_do("ingest")
        assert dispatched.startswith("Error: invalid parameter for action 'ingest'")
        assert "'source'" in dispatched


class TestCategorySeeAlso:
    """A category page can point at an action registered elsewhere (#3839)."""

    async def test_context_points_at_context_compose(self):
        text = await mem_do("help", params={"category": "context"})
        assert text.splitlines()[2] == (
            "See also: context_compose (category: pinned) assembles Pinned Context; "
            "the actions here detect agent configuration files and show their sync status."
        )

    @pytest.mark.parametrize("category", sorted(_CATEGORY_SEE_ALSO))
    def test_every_pointer_crosses_to_a_registered_action(self, category):
        target, _ = _CATEGORY_SEE_ALSO[category]
        assert category in {info.category for info in ACTIONS.values()}
        assert target in ACTIONS
        assert ACTIONS[target].category != category
