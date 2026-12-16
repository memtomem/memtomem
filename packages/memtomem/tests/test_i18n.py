"""Tests for i18n locale files (en.json / ko.json).

Validates that both locale files are well-formed JSON, share the same key
set, and preserve interpolation placeholders.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from .helpers import CTX_GATEWAY_JS_FILES, ctx_gateway_js_text

_LOCALES_DIR = (
    Path(__file__).resolve().parents[1] / "src" / "memtomem" / "web" / "static" / "locales"
)

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")

# Locale keys #1351 explicitly decided to keep identical in en and ko: proper
# nouns, format names, identifiers, and Git terms that should NOT be translated.
# Recorded so an i18n-completeness sweep does not re-flag them as a missing
# translation. Translating one of these is a deliberate act — drop it from this set
# in the same change. This is NOT an exhaustive list of every en==ko-identical
# value: filesystem paths (e.g. ``settings.ctx.user_canonical_path`` = ``~/.memtomem/``),
# brand names, and format tokens are identical by nature and intentionally not
# enumerated. (JSON / TOML code-fence headers are hard-coded JS literals, not locale
# keys, so they live in context-portal.js, not here.)
_INTENTIONALLY_UNTRANSLATED = {
    "settings.ctx.wiki_head",  # Git symbolic ref; renders as "HEAD: <sha>".
    "settings.ctx.create_name_placeholder",  # identifier example "my-{type}" (names are ASCII).
    "settings.ctx.guide_antigravity_cli",  # product name + CLI alias "Antigravity CLI (agy)".
    "settings.config.section.mmr",  # acronym; the Config section header is "MMR" in both.
    "settings.config.rrf_mix",  # "BM25 {bm25}% : Dense {dense}%" — product terms + format only.
}


def _load_locale(name: str) -> dict[str, str]:
    path = _LOCALES_DIR / f"{name}.json"
    assert path.exists(), f"Locale file missing: {path}"
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    assert isinstance(data, dict), f"{name}.json root must be an object"
    return data


@pytest.fixture(scope="module")
def en() -> dict[str, str]:
    return _load_locale("en")


@pytest.fixture(scope="module")
def ko() -> dict[str, str]:
    return _load_locale("ko")


class TestLocaleFiles:
    """Structural tests for locale JSON files."""

    def test_en_is_valid_json(self, en: dict[str, str]) -> None:
        assert len(en) > 0, "en.json must not be empty"

    def test_ko_is_valid_json(self, ko: dict[str, str]) -> None:
        assert len(ko) > 0, "ko.json must not be empty"

    def test_ko_has_all_en_keys(self, en: dict[str, str], ko: dict[str, str]) -> None:
        missing = set(en) - set(ko)
        assert not missing, f"Keys in en.json missing from ko.json: {sorted(missing)}"

    def test_en_has_all_ko_keys(self, en: dict[str, str], ko: dict[str, str]) -> None:
        orphan = set(ko) - set(en)
        assert not orphan, f"Keys in ko.json missing from en.json: {sorted(orphan)}"

    def test_remove_dialog_labels_its_chunk_count_as_current(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """#2537: the count comes from the status fetched when the dialog
        opened, and the sweep can delete more or fewer. The label must say
        the number is the current one, not promise that many."""
        key = "confirm.memory_dir_delete_chunks_label"
        assert en[key].endswith("(currently {count})")
        assert ko[key].endswith("(현재 {count}개)")

    def test_placeholder_parity(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Each key's {param} placeholders must match between en and ko."""
        mismatches: list[str] = []
        for key in en:
            if key not in ko:
                continue
            en_ph = set(_PLACEHOLDER_RE.findall(en[key]))
            ko_ph = set(_PLACEHOLDER_RE.findall(ko[key]))
            if en_ph != ko_ph:
                mismatches.append(f"  {key}: en={en_ph} ko={ko_ph}")
        assert not mismatches, "Placeholder mismatch:\n" + "\n".join(mismatches)

    def test_no_placeholder_sits_inside_square_brackets(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """A ``{param}`` inside ``[...]`` renders literally, braces and all.

        ``t()`` scans ``/\\{(\\w+)\\}|\\[([^\\]]+)\\]/g``. At an opening
        bracket the josa-marker arm wins and consumes everything up to the
        next ``]``; only the four known allomorph pairs are substituted, and
        anything else is "left verbatim" — so the user reads the parameter
        name. Caught in #2385 on a banner that wrote ``[{section}]`` to match
        the CLI's ``[embedding]`` style.

        Keyed on "a bracket group containing a brace", not on the one spelling
        that was fixed: ``[ {section} ]`` and ``[{a}/{b}]`` fail in production
        exactly the same way. Write the placeholder bare, or quote it.
        """
        offenders = [
            f"  {lang} {key}: {value}"
            for lang, table in (("en", en), ("ko", ko))
            for key, value in table.items()
            for group in re.findall(r"\[([^\]]+)\]", value)
            if "{" in group
        ]
        assert not offenders, "Placeholder inside a josa marker:\n" + "\n".join(offenders)

    @pytest.mark.parametrize(
        "value,is_offender",
        [
            ("The [{section}] section", True),
            ("The [ {section} ] section", True),
            ("between [{a}/{b}] here", True),
            ("{type}[을/를] 추가", False),
            ("{name}[이/가] 있다", False),
            ("{x}[은/는] 그리고 {y}[으로/로]", False),
            ("a bare [note] in prose", False),
            ("no brackets at all {param}", False),
        ],
    )
    def test_bracket_guard_catches_the_class_not_one_spelling(
        self, value: str, is_offender: bool
    ) -> None:
        """The guard above must accept every legitimate josa marker and reject
        every bracket group that swallows a placeholder."""
        found = any("{" in group for group in re.findall(r"\[([^\]]+)\]", value))
        assert found is is_offender

    def test_all_values_are_strings(self, en: dict[str, str], ko: dict[str, str]) -> None:
        for name, data in [("en", en), ("ko", ko)]:
            bad = [k for k, v in data.items() if not isinstance(v, str)]
            assert not bad, f"Non-string values in {name}.json: {bad}"

    def test_intentionally_untranslated_keys_stay_identical(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Allowlisted proper-noun / identifier / Git-term keys are intentionally
        the same string in both locales (#1351). If this fails because a value was
        translated, drop the key from ``_INTENTIONALLY_UNTRANSLATED``."""
        for key in sorted(_INTENTIONALLY_UNTRANSLATED):
            assert key in en, f"{key} missing from en.json"
            assert key in ko, f"{key} missing from ko.json"
            assert en[key] == ko[key], (
                f"{key} is allowlisted as intentionally untranslated but en/ko differ: "
                f"en={en[key]!r} ko={ko[key]!r} — if the translation is deliberate, "
                "remove it from _INTENTIONALLY_UNTRANSLATED"
            )

    def test_no_empty_values(self, en: dict[str, str], ko: dict[str, str]) -> None:
        for name, data in [("en", en), ("ko", ko)]:
            empty = [k for k, v in data.items() if not v.strip()]
            assert not empty, f"Empty values in {name}.json: {empty}"

    def test_wiki_dirty_tip_remediation_is_tier_portable(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The nav dirty-dot tooltip must lead with ``mm wiki commit`` —
        the remediation that works on every tier. The web Commit button is
        dev-mode-only (wiki write routes mount in dev), so a wording that
        ONLY points at the Wiki section sends prod users to an affordance
        that does not exist (0629 wiki-audit backlog f)."""
        for name, data in [("en", en), ("ko", ko)]:
            tip = data["settings.nav.ctx_wiki_dirty_tip"]
            assert "mm wiki commit" in tip, (
                f"{name}.json settings.nav.ctx_wiki_dirty_tip must name the "
                f"tier-portable `mm wiki commit` remediation; got: {tip!r}"
            )

    def test_wiki_behind_tip_remediation_is_runnable(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The wiki-behind badge tooltip must not recommend
        ``mm context update --all`` — that invocation is a usage error
        (``update`` requires ``ASSET_TYPE NAME``), and even with
        arguments ``--all`` means "this ONE asset across every known
        project", not "the N behind assets in THIS project" the badge
        counts (#1645). Lead with the tier-portable per-asset CLI
        remediation instead; the Wiki section's Update button is
        dev-mode-only, same as the dirty-tip case above."""
        for name, data in [("en", en), ("ko", ko)]:
            tip = data["settings.ctx.wiki_behind_tip"]
            assert "--all" not in tip, (
                f"{name}.json settings.ctx.wiki_behind_tip must not steer "
                f"users to any `--all` form — `mm context update --all` is a "
                f"usage error, and even `update <type> <name> --all` is the "
                f"cross-project axis, not this badge's per-project count; "
                f"got: {tip!r}"
            )
            assert "mm context update" in tip, (
                f"{name}.json settings.ctx.wiki_behind_tip must name the "
                f"per-asset `mm context update` remediation; got: {tip!r}"
            )

    def test_portal_drift_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The Projects-portal fleet-drift badge (#1649) needs both its badge
        label and tooltip in each locale, and the tooltip must recommend a
        runnable remediation: ``mm context status --all-projects`` (the read-only
        cross-project inspector the badge is fed from), not any ``--all`` update
        form (#1645 lesson — a usage error / wrong axis)."""
        for name, data in [("en", en), ("ko", ko)]:
            for key in (
                "settings.ctx.portal_drift_badge",
                "settings.ctx.portal_drift_tip",
            ):
                assert key in data, f"{name}.json missing {key}"
                assert data[key].strip(), f"{name}.json has empty {key}"
            tip = data["settings.ctx.portal_drift_tip"]
            assert "mm context status --all-projects" in tip, (
                f"{name}.json settings.ctx.portal_drift_tip must name the "
                f"runnable `mm context status --all-projects` inspector; "
                f"got: {tip!r}"
            )
            assert "update --all" not in tip, (
                f"{name}.json settings.ctx.portal_drift_tip must not steer to "
                f"an `update --all` form (#1645); got: {tip!r}"
            )

    def test_portal_status_error_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The Projects-portal status-check-failed badge (#1692) needs both its
        badge label and tooltip in each locale. Like the drift tip, the tooltip
        must name the runnable ``mm context status --all-projects`` inspector —
        but unlike drift it must NOT steer to Sync, because a failed status check
        is not Sync-remediable (drift is unknown, not confirmed)."""
        for name, data in [("en", en), ("ko", ko)]:
            for key in (
                "settings.ctx.portal_status_error_badge",
                "settings.ctx.portal_status_error_tip",
            ):
                assert key in data, f"{name}.json missing {key}"
                assert data[key].strip(), f"{name}.json has empty {key}"
            tip = data["settings.ctx.portal_status_error_tip"]
            assert "mm context status --all-projects" in tip, (
                f"{name}.json settings.ctx.portal_status_error_tip must name the "
                f"runnable `mm context status --all-projects` inspector; got: {tip!r}"
            )

    def test_portal_registry_warning_keys_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The Projects-portal registry read-failure banner (#1692) needs both
        of its messages in each locale; the row-skip variant must carry the
        ``{count}`` placeholder the banner substitutes."""
        for name, data in [("en", en), ("ko", ko)]:
            for key in (
                "settings.ctx.portal_registry_unavailable",
                "settings.ctx.portal_registry_rows_skipped",
            ):
                assert key in data, f"{name}.json missing {key}"
                assert data[key].strip(), f"{name}.json has empty {key}"
            assert "{count}" in data["settings.ctx.portal_registry_rows_skipped"], (
                f"{name}.json settings.ctx.portal_registry_rows_skipped must carry "
                f"the {{count}} placeholder"
            )

    def test_health_not_project_scoped_keys_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The health cards for sessions / working memory render a
        "not project-scoped" state instead of a count (#2281); both the label
        and its tooltip need a real translation in each locale."""
        for name, data in [("en", en), ("ko", ko)]:
            for key in (
                "settings.health.not_project_scoped",
                "settings.health.not_project_scoped_hint",
            ):
                assert key in data, f"{name}.json missing {key}"
                assert data[key].strip(), f"{name}.json has empty {key}"

    def test_runtime_probe_unavailable_keys_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The runtimes-unavailable chip (Portal) and badge (overview) from
        #1692 PR 6 need their label + tooltip pairs in each locale (no
        placeholders)."""
        for name, data in [("en", en), ("ko", ko)]:
            for key in (
                "settings.ctx.portal_runtimes_unavailable",
                "settings.ctx.portal_runtimes_unavailable_tip",
                "settings.ctx.portal_runtimes_retry_aria",
                "settings.ctx.overview_runtimes_unavailable",
                "settings.ctx.overview_runtimes_unavailable_tip",
            ):
                assert key in data, f"{name}.json missing {key}"
                assert data[key].strip(), f"{name}.json has empty {key}"
            # The Retry aria-label names the scope so it is distinguishable from
            # the registry / counts Retry controls on the same view.
            assert "{label}" in data["settings.ctx.portal_runtimes_retry_aria"], (
                f"{name}.json settings.ctx.portal_runtimes_retry_aria must carry "
                f"the {{label}} placeholder"
            )


_STATIC_JS_DIR = _LOCALES_DIR.parent


def _langchange_listener_body(text: str) -> str:
    """Sentinel-slice the langchange listener body in ``context-gateway.js``.

    Earlier specs used a lazy regex ``\\{(.+?)\\}\\);`` to grab the body —
    that pattern stops at the first ``});`` it sees, which fails the
    moment a call inside the listener body uses an inline object
    argument like::

        loadCtxDetail(type, name, { autoOpenDiff: true });

    The inline ``});`` is the call's closing parenthesis, not the
    listener's, but the lazy regex doesn't know that. Switch to a
    stable pair of sentinels: the listener's
    ``window.addEventListener('langchange', ...)`` registration on the
    upper end and the file's ``// Sync All button`` comment that
    immediately follows on the lower end. Both have been stable for
    months and are scoped to this single listener.

    See ``feedback_listener_body_lazy_regex_trips_inline_objects.md``
    (PR #840 review) — same pattern surfaced there and was fixed with
    the same sentinel slice.
    """
    start = text.find("window.addEventListener('langchange'")
    assert start >= 0, "langchange listener registration missing"
    end = text.find("// Sync All button", start)
    assert end > start, "couldn't locate end-of-listener sentinel"
    return text[start:end]


class TestNoHardcodedStrings:
    """Guard against regressions in i18n coverage for user-facing dialogs.

    Confirm dialogs and toast notifications must route through ``t()`` so they
    can be localized. This test scans the web UI's JS modules for call sites
    that build their text from raw JS template literals or English string
    literals instead of locale keys — the exact pattern #29 was filed to clear.
    """

    # JS files that render user-facing confirm/toast messages. Keep in sync
    # with the module split documented in feedback_js_module_split.md — new
    # files rendering dialogs or toasts should be added here.
    _SCANNED_FILES = (
        "app.js",
        "settings-maintenance.js",
        "settings-namespaces.js",
        "settings-config.js",
        "settings-hooks-watchdog.js",
        # context-gateway.js is split into fragments (#1517) — scan each so
        # a hardcoded string in any fragment is caught with its own file:line.
        *CTX_GATEWAY_JS_FILES,
        "context-portal.js",
        "wiki.js",
    )

    def test_install_guide_terminal_label_uses_i18n(self) -> None:
        """The install-guide code-fence "Terminal" header must render through
        ``t('settings.ctx.guide_code_header_terminal')``, not a bare literal
        (#1351). JSON / TOML headers are intentionally kept literal as format
        names, so they are not asserted here."""
        text = (_STATIC_JS_DIR / "context-portal.js").read_text(encoding="utf-8")
        assert "<span>Terminal</span>" not in text, (
            "context-portal.js still renders a bare <span>Terminal</span> — route the "
            "install-guide code-fence header through "
            "t('settings.ctx.guide_code_header_terminal') so it localizes."
        )
        assert "guide_code_header_terminal" in text, (
            "install guide should reference settings.ctx.guide_code_header_terminal"
        )

    def test_no_template_literal_toasts(self) -> None:
        r"""``showToast(\`...\`)`` with a backtick template literal means the
        message is built in JS rather than looked up from a locale file."""
        import re

        bad: list[str] = []
        pattern = re.compile(r"showToast\(`")
        for name in self._SCANNED_FILES:
            path = _STATIC_JS_DIR / name
            if not path.exists():
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    bad.append(f"  {name}:{lineno}: {line.strip()}")
        assert not bad, (
            "Found showToast call sites using template-literal strings — "
            "route through t('toast.<key>', { ... }) instead:\n" + "\n".join(bad)
        )

    def test_no_english_string_literal_toasts(self) -> None:
        """``showToast('Some English', ...)`` with a plain English literal
        (starts with a capital letter and ends with a letter/punctuation) is
        the pre-#29 pattern this PR removed. ``err.detail``-style dynamic
        messages with a ``t(...)`` fallback are fine and excluded."""
        import re

        bad: list[str] = []
        # Match showToast('Capital-letter-string', ...) — catches plain-English
        # literals. Excludes showToast(t(...), ...) and showToast(<var>, ...).
        pattern = re.compile(r"showToast\(\s*['\"][A-Z]")
        for name in self._SCANNED_FILES:
            path = _STATIC_JS_DIR / name
            if not path.exists():
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    bad.append(f"  {name}:{lineno}: {line.strip()}")
        assert not bad, (
            "Found showToast call sites with hardcoded English literals — "
            "route through t('toast.<key>', { ... }) instead:\n" + "\n".join(bad)
        )

    def test_no_hardcoded_confirm_titles(self) -> None:
        """``showConfirm({ title: 'Foo', ... })`` with a plain English title
        bypasses i18n. All confirm titles must come from ``t('confirm.*')``.

        Restricts the match to the showConfirm block itself (``title:`` inside
        the first few lines after ``showConfirm(``) — other ``title:`` fields
        in unrelated config-section definitions are intentionally ignored."""
        import re

        # Multiline: `showConfirm({` followed within ~4 lines by a `title:`
        # holding a capital-letter English literal.
        pattern = re.compile(
            r"showConfirm\s*\(\s*\{[^}]{0,400}?title:\s*['\"][A-Z][A-Za-z ]+['\"]",
            re.DOTALL,
        )
        bad: list[str] = []
        for name in self._SCANNED_FILES:
            path = _STATIC_JS_DIR / name
            if not path.exists():
                continue
            text = path.read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                lineno = text.count("\n", 0, match.start()) + 1
                snippet = (
                    match.group(0).split("\n", 2)[1].strip()
                    if "\n" in match.group(0)
                    else match.group(0)[:120]
                )
                bad.append(f"  {name}:{lineno}: {snippet}")
        assert not bad, (
            "Found showConfirm titles with hardcoded English — "
            "route through t('confirm.<key>_title') instead:\n" + "\n".join(bad)
        )

    def test_issue_29_new_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Structural guard: the specific keys introduced for #29 must exist
        in both locale files. A regression that deletes them would leak raw
        keys into the UI rather than Korean translations."""
        required = {
            "common.confirm",
            "common.replace",
            "common.merge",
            "common.expire",
            "common.sync",
            "confirm.chunk_delete_title",
            "confirm.chunk_delete_msg",
            "confirm.chunk_delete_simple_msg",
            "confirm.bulk_delete_title",
            "confirm.bulk_delete_msg",
            "confirm.source_delete_title",
            "confirm.source_delete_msg",
            "confirm.merge_dupe_title",
            "confirm.merge_dupe_keep_a_msg",
            "confirm.merge_dupe_keep_b_msg",
            "confirm.expire_title",
            "confirm.expire_msg",
            "confirm.hooks_replace_title",
            "confirm.hooks_replace_msg",
            "confirm.hooks_sync_title",
            "confirm.hooks_sync_msg",
            "toast.indexed_count",
            "toast.saved_to_file",
            "toast.upload_complete",
            "toast.tagged_count",
            "toast.query_saved",
            "toast.query_deleted",
            "toast.query_removed",
            "toast.exported_count",
            "toast.indexing_files",
            "toast.indexed_files_chunks",
            "toast.bulk_delete_partial",
            "toast.bulk_delete_ok",
            "toast.expired_count",
            "toast.imported_count",
            "toast.ns_renamed",
            "toast.fields_rejected",
            "toast.settings_updated_count",
            "toast.reindex_partial",
            "toast.reindex_complete",
            "toast.hooks_warnings",
            "toast.request_failed",
            "toast.unexpected_response",
            "toast.sync_failed",
            "toast.create_failed",
            "toast.refresh_complete",
            "toast.name_required",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"Keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Keys missing from ko.json: {sorted(missing_ko)}"

    def test_rfc_304_provider_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Vendor labels for the memory-dirs tree (RFC #304 Phase 2). Key
        names mirror the server-side ``provider`` wire value from
        ``_CATEGORY_TO_PROVIDER`` (``openai``, not ``codex``); deleting
        any of these would leak the raw key string into the UI via
        ``t()``'s fallback path."""
        required = {
            "sources.memory_dirs.provider.user",
            "sources.memory_dirs.provider.claude",
            "sources.memory_dirs.provider.openai",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"Provider keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Provider keys missing from ko.json: {sorted(missing_ko)}"

    def test_no_template_literal_textcontent_count(self) -> None:
        """``el.textContent = `${expr} chunks/sources/files``` must route
        through ``t()`` with a ``{count}`` placeholder so plural noun forms
        can be localized. Added in #698 to extend the guard beyond
        ``showToast``/``showConfirm`` into direct DOM assignments.

        Known regex limits (acceptable for a regression guard, not an
        exhaustive scan): requires whitespace between the ``${...}`` and
        the noun, and the inner expression must not contain ``}`` (so
        ``${foo({k: 1})}`` slips through). Both shapes are uncommon and
        would still produce English copy that a code reviewer should
        catch — the regex's job is to lock in the specific
        ``${count} chunks/sources/files`` regression."""
        pattern = re.compile(r"\.textContent\s*=\s*`\$\{[^`}]+\}\s+(chunks|sources|files)\b")
        bad: list[str] = []
        for name in self._SCANNED_FILES:
            path = _STATIC_JS_DIR / name
            if not path.exists():
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    bad.append(f"  {name}:{lineno}: {line.strip()}")
        assert not bad, (
            "Found textContent assignments with hardcoded plural-noun template "
            "literals — route through t('<key>', { count: ... }) instead:\n" + "\n".join(bad)
        )

    def test_no_hardcoded_tags_empty_state(self) -> None:
        """``app.js`` ``loadTags()`` must not re-introduce the literal
        ``'No tags yet'`` / ``'Run Auto-Tag to generate tags'`` empty state.
        Replaced in #698 with ``t('tags.empty_msg')`` /
        ``t('tags.empty_hint')``. Targeted regression guard — ``emptyState()``
        has ~19 callers with similar shape that we are not sweeping yet."""
        text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        forbidden = ["'No tags yet'", "'Run Auto-Tag to generate tags'"]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #698 empty-state literals in app.js: {bad}. "
            "Use t('tags.empty_msg') / t('tags.empty_hint') instead."
        )

    def test_no_hardcoded_search_empty_states(self) -> None:
        """The Search tab's empty, no-result and failure states rendered in
        English under the Korean locale (seen on the web demo). They must go
        through ``t('search.empty_text')`` / ``t('search.no_results')`` /
        ``t('search.no_results_hint')`` / ``t('search.failed')``."""
        text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        forbidden = [
            "'Enter a query to search'",
            "'No results found'",
            "'Try different keywords or filters'",
            "'Search failed'",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, f"Found hardcoded Search empty-state literals in app.js: {bad}"

    def test_embedding_mismatch_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The embedding-mismatch banner (#976) must route through locale
        keys with their interpolation placeholders intact. Deleting a key or
        dropping a placeholder would leak the raw key / break the {detail}
        substitution into the banner ``checkEmbeddingMismatch()`` builds."""
        required = {
            "banner.emb_mismatch": {"details"},
            "banner.emb_mismatch_dimension": {"db", "config"},
            "banner.emb_mismatch_model": {"db", "config"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Embedding-mismatch keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Embedding-mismatch keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Embedding-mismatch placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_embedding_mismatch(self) -> None:
        """``app.js`` ``checkEmbeddingMismatch()`` must not re-introduce the
        English banner literals (#976). The banner facts are now built from
        ``t('banner.emb_mismatch*')`` — these substrings would mean the text
        regressed to an inline template literal that never localizes."""
        text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        forbidden = [
            "Embedding mismatch",
            "Search may not work until resolved",
            "dimension: DB",
            "model: DB",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #976 embedding-mismatch literals in app.js: {bad}. "
            "Use t('banner.emb_mismatch') / t('banner.emb_mismatch_dimension') / "
            "t('banner.emb_mismatch_model') instead."
        )

    def test_emb_mismatch_rerenders_on_langchange(self) -> None:
        """The embedding banner fires at module load (``checkEmbeddingMismatch()``)
        and can resolve before ``I18N.init()`` populates the locale cache, so
        ``t()`` would render raw ``banner.emb_mismatch*`` keys. The fix caches
        the payload and re-renders on ``langchange`` (init dispatches a one-shot
        langchange once the cache is ready). Pin that wiring so a refactor can't
        silently reintroduce the race. See feedback_i18n_init_order_race.md.
        """
        text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        assert "function renderEmbMismatchBanner" in text, (
            "renderEmbMismatchBanner() helper missing — the banner text must be "
            "re-renderable independent of the initial fetch so langchange can refresh it."
        )
        # Slice the first langchange listener: from its registration to the
        # stable ``checkEmbeddingMismatch();`` call that immediately follows the
        # listener block. Sentinel slice (not a lazy ``});`` regex) per
        # feedback_listener_body_lazy_regex_trips_inline_objects.md.
        start = text.find("window.addEventListener('langchange'")
        end = text.find("checkEmbeddingMismatch();", start)
        assert 0 <= start < end, "could not locate the langchange listener block in app.js"
        assert "renderEmbMismatchBanner()" in text[start:end], (
            "the langchange listener must call renderEmbMismatchBanner() so the banner "
            "doesn't show raw locale keys when checkEmbeddingMismatch() wins the race "
            "against I18N.init() (feedback_i18n_init_order_race.md)."
        )

    def test_index_progress_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The Index streaming progress labels (#1027) must route through locale
        keys with their interpolation placeholders intact, so the SSE handler's
        in-progress / complete labels localize."""
        required = {
            "index.progress_files": {"done", "total"},
            "index.progress_done": {"count"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Index-progress keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Index-progress keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Index-progress placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_index_progress(self) -> None:
        """``app.js`` SSE indexing handler must not rebuild the streaming
        progress labels (#1027) as inline template literals. These interpolated
        substrings only existed in the pre-i18n labels; their return means the
        text regressed off ``t('index.progress_*')``."""
        text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        forbidden = [
            "${event.files_total} files",
            "${event.total_files} files",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #1027 streaming-label literals in app.js: {bad}. "
            "Use t('index.progress_files', {done, total}) / "
            "t('index.progress_done', {count}) instead."
        )

    def test_force_unsafe_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """ADR-0006 PR-B — the bulk-index ``force_unsafe`` toggle labels and the
        blocked-file surfacing strings must route through locale keys in both
        locales, with the two blocked toasts keeping their ``{count}``
        placeholder so the surfaced skip count localizes."""
        required = {
            "index.force_unsafe": set(),
            "index.force_unsafe_title": set(),
            "index.indexing": set(),
            "index.result.blocked": set(),
            "sources.memory_dirs.add_force_unsafe": set(),
            "toast.index_blocked": {"count"},
            "toast.index_blocked_project_shared": {"count"},
            "toast.index_failed": {"error"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"force_unsafe keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"force_unsafe keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "force_unsafe placeholder drift:\n" + "\n".join(bad_ph)

    def test_redaction_stats_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """ADR-0006 PR-B audit surface — the Settings → Redaction panel labels
        must route through locale keys in both locales, with the error string
        keeping its ``{error}`` placeholder."""
        required = {
            "settings.nav.redaction": set(),
            "settings.nav.redaction_sub": set(),
            "settings.redaction.title": set(),
            "settings.redaction.desc": set(),
            "settings.redaction.refresh": set(),
            "settings.redaction.by_tool_heading": set(),
            "settings.redaction.surface_col": set(),
            "settings.redaction.outcome.blocked": set(),
            "settings.redaction.outcome.blocked_project_shared": set(),
            "settings.redaction.outcome.bypassed": set(),
            "settings.redaction.outcome.pass": set(),
            "settings.redaction.empty": set(),
            "settings.redaction.error": {"error"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"redaction keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"redaction keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "redaction placeholder drift:\n" + "\n".join(bad_ph)

    def test_decay_scan_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The Decay scan status messages (#1024) must route through locale keys,
        with the scan-failed key keeping its ``{error}`` detail placeholder."""
        required = {
            "settings.decay.no_expire": set(),
            "settings.decay.scan_failed": {"error"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Decay keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Decay keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Decay placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_decay_messages(self) -> None:
        """``settings-maintenance.js`` ``runDecayScan()`` must not rebuild its
        status messages (#1024) as English literals. Substrings are scoped to
        the decay strings — the dedup ``'Scan failed'`` empty state (no colon)
        is a separate concern (#1025) and intentionally not matched here."""
        text = (_STATIC_JS_DIR / "settings-maintenance.js").read_text(encoding="utf-8")
        forbidden = [
            "'No chunks to expire.'",
            "'Scan failed: ' +",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #1024 decay-scan literals in settings-maintenance.js: {bad}. "
            "Use t('settings.decay.no_expire') / t('settings.decay.scan_failed', {error}) instead."
        )

    def test_settings_recovery_done_key_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The settings recovery flow (#1023) localizes its completion buttons
        via ``common.done`` and reuses the existing ``toast.fts_rebuilt`` key
        (with its ``{count}``) for the FTS-rebuild fallback toast."""
        required = {"common.done": set(), "toast.fts_rebuilt": {"count"}}
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Recovery keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Recovery keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Recovery placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_settings_recovery(self) -> None:
        """``settings-config.js`` recovery handlers must not rebuild the
        completion labels / FTS fallback toast as English literals (#1023).
        ``res.message`` (API-provided text) is intentionally preserved as the
        primary, so only the fallback literal and the button text are pinned."""
        text = (_STATIC_JS_DIR / "settings-config.js").read_text(encoding="utf-8")
        forbidden = [
            "btn.textContent = 'Done'",
            "FTS rebuilt: ${res.rebuilt_rows}",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #1023 recovery literals in settings-config.js: {bad}. "
            "Use t('common.done') / t('toast.fts_rebuilt', {count}) instead."
        )

    def test_search_history_chip_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Search history / recent-chip labels (#1021) must come from locale
        keys (no interpolation)."""
        required = {
            "search.history_remove_title",
            "search.history_clear",
            "search.recent_label",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"Search-history keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Search-history keys missing from ko.json: {sorted(missing_ko)}"

    def test_no_hardcoded_search_history_chips(self) -> None:
        """``app.js`` ``renderHistoryDropdown()`` / ``renderRecentChips()`` must
        not re-introduce the English history/recent literals (#1021). Substrings
        are scoped to these widgets — the saved-chip ``title="Remove"`` button is
        out of scope and intentionally not matched."""
        text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        forbidden = [
            "'Clear history'",
            'history-remove" title="Remove"',
            'recent-chips-label">Recent:',
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #1021 search-history literals in app.js: {bad}. Use "
            "t('search.history_clear') / t('search.history_remove_title') / "
            "t('search.recent_label') instead."
        )

    def test_ctx_create_name_placeholder_key_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The Context Gateway create-form name placeholder (#1022) routes
        through a key with a ``{type}`` placeholder so the same example works
        across locales (skill/agent/command/mcp-server). The Name/Content
        labels and content placeholder were already localized."""
        required = {"settings.ctx.create_name_placeholder": {"type"}}
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Ctx create-name key missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Ctx create-name key missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Ctx create-name placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_ctx_create_name_placeholder(self) -> None:
        """``context-gateway.js`` create form must not rebuild the name input
        placeholder as a raw ``my-${type...}`` template literal (#1022)."""
        text = ctx_gateway_js_text()
        assert 'placeholder="my-${type' not in text, (
            "Found re-introduced #1022 hardcoded name placeholder in context-gateway.js. "
            "Use t('settings.ctx.create_name_placeholder', { type: type.slice(0, -1) })."
        )

    def test_move_copy_modal_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The B-6 #1289 per-artifact Move/Copy destination modal must source
        every label/toast from ``settings.ctx.move_copy*`` keys in both locales,
        with the interpolating keys keeping their placeholders. The tier radio
        reuses the existing ``settings.ctx.tier_option_*`` keys (covered by the
        general parity test), so they are not re-listed here."""
        required = {
            "settings.ctx.move_copy": set(),
            "settings.ctx.move_copy_tooltip": set(),
            "settings.ctx.move_copy_title": set(),
            # Constrained mcp-servers variant (#1314) — no interpolation.
            "settings.ctx.move_copy_mcp_title": set(),
            "settings.ctx.move_copy_mcp_note": set(),
            "settings.ctx.move_copy_mcp_no_dest": set(),
            "settings.ctx.move_copy_subject": {"type", "name", "from"},
            "settings.ctx.move_copy_mode_label": set(),
            "settings.ctx.move_copy_mode_copy": set(),
            "settings.ctx.move_copy_mode_move": set(),
            "settings.ctx.move_copy_tier_label": set(),
            "settings.ctx.move_copy_project_label": set(),
            "settings.ctx.move_copy_rename_label": set(),
            "settings.ctx.move_copy_rename_placeholder": set(),
            "settings.ctx.move_copy_preview": {"dest", "dst"},
            "settings.ctx.move_copy_collision": set(),
            "settings.ctx.move_copy_apply": set(),
            "settings.ctx.move_copy_shared_confirm_title": set(),
            "settings.ctx.move_copy_shared_confirm_message": set(),
            "settings.ctx.move_copy_shared_confirm_btn": set(),
            "settings.ctx.move_copy_sync_now": set(),
            "settings.ctx.move_copy_sync_done": set(),
            "settings.ctx.move_success": {"type", "name", "dst"},
            "settings.ctx.copy_success": {"type", "name", "dst"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Move/Copy keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Move/Copy keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Move/Copy placeholder drift:\n" + "\n".join(bad_ph)

    def test_pull_picker_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The ADR-0030 PR-D2 Pull picker sources every label / badge / toast /
        confirm-dialog string from ``settings.ctx.pull*`` keys in both locales,
        with the interpolating keys keeping their placeholders. The destination
        tier radio reuses the existing ``settings.ctx.tier_option_*`` keys
        (covered by the general parity test), so they are not re-listed here. The
        badge keys are indexed by the engine enums (``content_status`` /
        ``gate_status``); a missing one would render the raw key in the table."""
        required = {
            "settings.ctx.pull": set(),
            "settings.ctx.pull_tooltip": set(),
            "settings.ctx.pull_title": set(),
            "settings.ctx.pull_subject": {"type", "name"},
            "settings.ctx.pull_dest_label": set(),
            "settings.ctx.pull_source_label": set(),
            "settings.ctx.pull_loading": set(),
            "settings.ctx.pull_nothing": {"type"},
            "settings.ctx.pull_ambiguous": set(),
            "settings.ctx.pull_auto": set(),
            "settings.ctx.pull_override": set(),
            "settings.ctx.pull_override_warning": set(),
            "settings.ctx.pull_overwrite": set(),
            "settings.ctx.pull_force_unsafe": set(),
            "settings.ctx.pull_apply": set(),
            "settings.ctx.pull_success": {"type", "name", "from"},
            "settings.ctx.pull_gate_hard_refuse": set(),
            "settings.ctx.pull_host_confirm_title": set(),
            "settings.ctx.pull_host_confirm_message": set(),
            "settings.ctx.pull_shared_confirm_title": set(),
            "settings.ctx.pull_shared_confirm_message": set(),
            # content_status badges (ContentStatus enum, minus never-shown values).
            "settings.ctx.pull_status_new": set(),
            "settings.ctx.pull_status_differs": set(),
            "settings.ctx.pull_status_identical": set(),
            "settings.ctx.pull_status_landing_error": set(),
            "settings.ctx.pull_status_store_error": set(),
            "settings.ctx.pull_status_not_importable": set(),
            # gate_status badges (GateStatus enum).
            "settings.ctx.pull_gate_ok": set(),
            "settings.ctx.pull_gate_blocked": set(),
            "settings.ctx.pull_gate_requires_unsafe_confirmation": set(),
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Pull picker keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Pull picker keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Pull picker placeholder drift:\n" + "\n".join(bad_ph)

    def test_ctx_p0_onboarding_keys_jargon_free(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """ADR-0026 P0/P1a onboarding copy (#1353): the primer / flow-diagram /
        glossary / status-legend keys, the P1a Simple-mode verdict / 3-state /
        toggle copy, and the rewritten Move/Copy shared-confirm message must
        exist in both locales AND must not leak the raw ``canonical`` /
        ``project_shared`` jargon they were added to replace.

        Scoped to these user-facing onboarding strings on purpose — other keys
        still use those tokens deliberately (wiki / empty-hint copy), so this is
        a targeted regression pin, not a blanket denylist. The write-blocked /
        no-fanout tooltips are pinned separately by
        ``test_ctx_scope_id_tooltips_jargon_free`` (#1352)."""
        new_keys = [
            "settings.ctx.primer",
            "settings.ctx.store_label",
            "settings.ctx.flow_aria",
            "settings.ctx.runtimes_glossary",
            "settings.ctx.tier_glossary",
            "settings.ctx.status_legend",
            "settings.ctx.cwd_marker",
            # ADR-0026 P1a Simple mode — comprehension copy that must stay
            # jargon-free for first-time users (the whole point of Simple mode).
            "settings.ctx.simple_toggle",
            "settings.ctx.simple_verdict_action",
            "settings.ctx.simple_verdict_attention",
            "settings.ctx.simple_verdict_empty",
            "settings.ctx.simple_verdict_clear",
            "settings.ctx.status_simple_in_tools",
            "settings.ctx.status_simple_needs_sync",
            "settings.ctx.status_simple_not_saved",
            "settings.ctx.status_simple_attention",
            "settings.ctx.status_simple_empty",
            "settings.ctx.simple_manage",
            "settings.ctx.simple_empty_hint",
            # ADR-0026 P1b inline actions + D-D cross-tier empty summary —
            # screen-reader / comprehension copy that must also stay jargon-free.
            "settings.ctx.simple_sync_aria",
            "settings.ctx.simple_import_aria",
            "settings.ctx.simple_cross_tier_label",
            "settings.ctx.simple_cross_tier_entry",
        ]
        for key in new_keys:
            assert key in en, f"P0 onboarding key missing from en.json: {key}"
            assert key in ko, f"P0 onboarding key missing from ko.json: {key}"
        jargon_free = [*new_keys, "settings.ctx.move_copy_shared_confirm_message"]
        leaks: list[str] = []
        for key in jargon_free:
            for name, locale in [("en", en), ("ko", ko)]:
                value = locale[key]
                for token in ("canonical", "project_shared"):
                    if token in value:
                        leaks.append(f"  {name} {key}: contains raw '{token}'")
        assert not leaks, (
            "ADR-0026 P0 onboarding copy must not expose raw canonical/"
            "project_shared jargon:\n" + "\n".join(leaks)
        )

    def test_ctx_scope_id_tooltips_jargon_free(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """#1352: the sync-disabled / write-blocked / no-fanout tooltips used to
        leak raw scope IDs (``project_local`` / ``project_shared``) and the
        undefined ``fan-out`` term straight into user-facing prose. They now
        resolve to the localized tier labels (Project (local) / Project (shared)
        / 프로젝트(로컬) / 프로젝트(공유)) and plain "synced to runtimes" wording.

        Pin both that the keys exist in both locales and that their values stay
        free of the raw identifiers, so a future edit can't silently reintroduce
        the jargon these strings were rewritten to remove."""
        keys = [
            "settings.ctx.matrix_sync_disabled_title",
            "settings.ctx.project_local_no_fanout_tooltip",
            "settings.ctx.tier_no_fanout_annotation",
            "settings.ctx.write_blocked_user_tooltip",
            "settings.ctx.write_blocked_project_local_tooltip",
        ]
        forbidden = ("project_local", "project_shared", "fan-out", "fanout")
        leaks: list[str] = []
        for key in keys:
            for name, locale in [("en", en), ("ko", ko)]:
                assert key in locale, f"{name}.json missing scope-ID tooltip key: {key}"
                value = locale[key]
                for token in forbidden:
                    if token in value:
                        leaks.append(f"  {name} {key}: contains raw '{token}'")
        assert not leaks, (
            "#1352 scope-ID tooltips must not expose raw project_local/"
            "project_shared/fan-out jargon:\n" + "\n".join(leaks)
        )

    def test_ctx_enroll_term_renamed_to_activate(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """#1352: the Projects-board "enroll" copy (the first-run jargon flagged
        in the smoke test) was renamed to "Activate" / "활성화" across the
        per-project sync action, its states, and the related sync/move-copy
        errors. The i18n KEYS keep the internal ``enroll`` concept name (it
        mirrors the #1203 known-projects backend contract and the
        ``_ctxPortalEnroll`` / ``.ctx-portal-enroll`` SPA code), but the user-
        facing VALUES must no longer say "enroll" (en) or "등록" (ko).

        Korean ``등록`` is overloaded (Add Project / register-as-source / runtime
        registration all use it legitimately), so this is scoped to these nine
        enrollment keys, not a blanket denylist."""
        keys = [
            "settings.ctx.matrix_sync_not_enrolled_title",
            "settings.ctx.error_sync_not_enrolled",
            "settings.ctx.cascade_unavailable_hint",
            "settings.ctx.move_copy_mcp_no_dest",
            "settings.ctx.sync_all_not_enrolled_tooltip",
            "settings.ctx.portal_enroll",
            "settings.ctx.portal_enroll_aria",
            "settings.ctx.portal_enroll_tip",
            "settings.ctx.portal_enroll_success",
        ]
        leaks: list[str] = []
        for key in keys:
            assert key in en, f"en.json missing enrollment key: {key}"
            assert key in ko, f"ko.json missing enrollment key: {key}"
            if "enroll" in en[key].lower():
                leaks.append(f"  en {key}: still says 'enroll' — {en[key]!r}")
            if "등록" in ko[key]:
                leaks.append(f"  ko {key}: still says '등록' — {ko[key]!r}")
        assert not leaks, (
            "#1352 enrollment copy must use Activate/활성화, not enroll/등록:\n" + "\n".join(leaks)
        )

    def test_ctx_storage_vocab_surface_split(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """#1352: the user/project_shared/project_local axis used to surface as
        the undefined-jargon word ``tier`` (the first-time-user complaint) while
        the hooks fan-out target leaked the overloaded ``scope`` word. The fix
        splits by surface (ADR-0016 §2, §"Conceptual split"): artifact-residency
        copy now says ``store`` / "Stored in" (KO ``저장소`` / "저장 위치"); the
        hooks fan-out target says ``target`` (KO ``대상``), since ADR-0015
        reserves "scope" for the per-request project-root selector.

        The i18n KEY names keep the internal ``tier_*`` concept and the
        ``{tier}`` placeholder (ADR-0016 §2 keeps "tier" as the code/concept
        word; only the code identifier ``target_scope`` and CLI ``--scope`` are
        likewise frozen). This pins the user-facing VALUES so a future edit can't
        silently reintroduce "tier"/"scope" on these surfaces. Scoped to the
        rewritten keys — "tier" stays legitimate in glossary/concept copy and key
        names, so this is a targeted regression pin, not a blanket denylist."""
        # Artifact-residency surfaces — values must not say "tier" (EN) or
        # "계층" / "티어" (KO). These keys carry no ``{tier}`` placeholder.
        artifact_keys = [
            "settings.ctx.move_copy_tooltip",
            "settings.ctx.move_copy_mcp_note",
            "settings.ctx.move_copy_tier_label",
            "settings.ctx.move_copy_shared_confirm_title",
            "settings.ctx.confirm_sync",
            "settings.ctx.confirm_sync_all",
            "settings.ctx.simple_empty_hint",
            "settings.ctx.simple_cross_tier_label",
            "settings.ctx.empty_hint_mcp_project_only",
            "settings.ctx.empty_hint_user",
            "settings.ctx.project_local_no_fanout_tooltip",
            "settings.ctx.write_blocked_user_tooltip",
            "settings.ctx.write_blocked_project_local_tooltip",
            "settings.ctx.write_blocked_user_banner",
            "settings.ctx.write_blocked_project_local_banner",
            "settings.ctx.host_write_confirm_message",
            "settings.ctx.host_write_confirm_btn",
            "settings.ctx.detail.meta_scope",
            "settings.ctx.sync_all_tooltip",
            "settings.ctx.skills_sync_tooltip",
            "settings.ctx.commands_sync_tooltip",
            "settings.ctx.agents_sync_tooltip",
        ]
        # Hooks fan-out target surfaces — values must say "target", not the
        # overloaded "scope" (EN) / "스코프" / "범위" (KO).
        hooks_keys = [
            "settings.hooks.target_label_user",
            "settings.hooks.duplicate_banner_one",
            "settings.hooks.duplicate_banner_many",
            "settings.hooks.unscanned_canonical_row",
            "settings.hooks.unscanned_target_row",
            "toast.sync_scope_changed",
        ]
        leaks: list[str] = []
        for key in artifact_keys:
            assert key in en, f"en.json missing storage-vocab key: {key}"
            assert key in ko, f"ko.json missing storage-vocab key: {key}"
            if "tier" in en[key].lower():
                leaks.append(f"  en {key}: still says 'tier' — {en[key]!r}")
            for token in ("계층", "티어"):
                if token in ko[key]:
                    leaks.append(f"  ko {key}: still says '{token}' — {ko[key]!r}")
        for key in hooks_keys:
            assert key in en, f"en.json missing hooks-target key: {key}"
            assert key in ko, f"ko.json missing hooks-target key: {key}"
            if "scope" in en[key].lower():
                leaks.append(f"  en {key}: still says 'scope' — {en[key]!r}")
            for token in ("스코프", "범위"):
                if token in ko[key]:
                    leaks.append(f"  ko {key}: still says '{token}' — {ko[key]!r}")
        # JS cold-boot fallbacks (rendered when the locale fetch is still in
        # flight and t() echoes the key) bypass the JSON above — pin the hooks
        # duplicate-banner fallback literals to the new "target" wording too.
        watchdog_js = (_STATIC_JS_DIR / "settings-hooks-watchdog.js").read_text(encoding="utf-8")
        for stale in ("Active scope:", "tier (${path})"):
            if stale in watchdog_js:
                leaks.append(f"  settings-hooks-watchdog.js: stale fallback literal {stale!r}")
        # index.html carries the same class of pre-hydration fallback: the
        # static inline default text inside the Move/Copy modal's data-i18n
        # elements is what the user sees before the locale JSON loads.
        index_html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        for stale in ("Destination tier", "shared tier"):
            if stale in index_html:
                leaks.append(f"  index.html: stale inline-default literal {stale!r}")
        assert not leaks, (
            "#1352 storage vocab: artifact surfaces must say store/Stored in "
            "(저장소/저장 위치) and hooks must say target (대상):\n" + "\n".join(leaks)
        )

    def test_ctx_settings_namespace_no_raw_jargon(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """ADR-0026 §Validation (#1353): a namespace-wide backstop that fails if
        raw implementation vocabulary re-enters *any* user-facing
        ``settings.ctx.*`` string. The per-key pins above
        (``test_ctx_p0_onboarding_keys_jargon_free`` etc.) only cover an
        enumerated key list, so a *newly added* key can slip jargon past review
        until someone remembers to extend the list. This scan covers the whole
        Context Gateway copy namespace, so new keys are guarded by default.

        ADR-0026 §Validation asks for exactly this guard, but warns a blanket
        denylist over ``settings.ctx.*`` would false-positive — so two
        legitimate-use classes are allowlisted, and only for ``canonical``:

        * **Wiki surface** (exact ``settings.ctx.wiki_`` key prefix) —
          "canonical" is the real product term for the wiki's canonical/override
          model; the nav glossary even *requires* it be defined
          (``test_ctx_nav_sub_glossary_consistency``).
        * **Path placeholder** ``{canonical}`` — the empty-state hints render the
          on-disk store path through this i18n placeholder, not as bare prose.

        Every other token (``project_shared`` / ``project_local`` / ``fan-out`` /
        ``fanout`` / ``target_scope``) is request/identifier vocabulary
        (ADR-0015 / ADR-0016) and is forbidden in ``settings.ctx.*`` values
        outright. The allowlist is token-specific: a wiki key that leaked
        ``project_shared`` still fails. Key *names* may keep the internal concept
        words — only the rendered VALUES are scanned.

        If a new string legitimately needs one of these terms (e.g. a new wiki
        surface), widen the allowlist below with a comment explaining why, rather
        than relaxing the assertion."""
        strict = ("project_shared", "project_local", "fan-out", "fanout", "target_scope")
        leaks: list[str] = []
        for name, locale in [("en", en), ("ko", ko)]:
            for key, value in locale.items():
                if not key.startswith("settings.ctx.") or not isinstance(value, str):
                    continue
                # Case-insensitive so capitalized re-introductions ("Fan-out",
                # "Canonical", "PROJECT_SHARED") can't slip past the guard.
                folded = value.casefold()
                for token in strict:
                    if token in folded:
                        leaks.append(f"  {name} {key}: raw '{token}' — {value!r}")
                # ``canonical`` is legitimate only on the wiki surface
                # (``settings.ctx.wiki_*``) and as the ``{canonical}`` store-path
                # placeholder; bare prose anywhere else is the regression we guard
                # against. The wiki predicate is an exact prefix — not
                # ``"wiki" in key`` — so a future non-wiki key that merely
                # contains the substring can't silently earn the exemption.
                if "canonical" in folded and not key.startswith("settings.ctx.wiki_"):
                    if "canonical" in folded.replace("{canonical}", ""):
                        leaks.append(
                            f"  {name} {key}: bare 'canonical' (not the "
                            f"{{canonical}} placeholder, not a wiki key) — {value!r}"
                        )
        assert not leaks, (
            "ADR-0026 §Validation: user-facing settings.ctx.* copy must not "
            "expose raw canonical / project_shared / project_local / fan-out / "
            "target_scope jargon (the #1352 purge must not regress). If a term "
            "is legitimately user-facing, extend this test's allowlist with a "
            "comment:\n" + "\n".join(leaks)
        )

    def test_wiki_surface_canonical_ko_not_transliterated(self, ko: dict[str, str]) -> None:
        """#1418: the wiki section body keeps ``canonical`` as its real product
        term (ADR-0008 / ``mm wiki`` / the in-browser editor all use it, and the
        nav glossary pins it — ``test_ctx_nav_sub_glossary_consistency``), but ko
        must use ONE consistent form: the English word, never the phonetic
        transliteration ``캐노니컬``.

        The surface mixed ``캐노니컬`` (``wiki_desc`` / ``wiki_diff_title`` /
        ``wiki_seed_hint``) with English ``Canonical`` (the ``wiki_canonical_*``
        family) within a single surface. The maintainer decision on #1418
        (``needs-maintainer-decision``) was to keep ``canonical`` and
        de-transliterate ko — ADR-0026 D-A's ``canonical``→``Store`` remap is
        tied to the project ``.memtomem/`` Store axis, which the tier-less
        host-global wiki has no analogue of, so it does not transfer here. This
        pins the decision so the transliteration cannot regress in."""
        offenders = sorted(
            key
            for key, value in ko.items()
            if key.startswith("settings.ctx.wiki_")
            and isinstance(value, str)
            and "캐노니컬" in value
        )
        assert not offenders, (
            "#1418: ko wiki copy must use the English term 'canonical' / "
            "'Canonical', not the transliteration '캐노니컬' (one consistent ko "
            "form across the wiki surface). Offending keys: " + ", ".join(offenders)
        )

    def test_ctx_command_artifact_label_has_no_custom_prefix(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """#1352 artifact-type label glossary: the "commands" type was branded
        "Custom Commands" / "커스텀 명령어" / "사용자 정의 명령어" while the other
        three types (Skill / Subagent / MCP Server) are adjective-free. Drop the
        "Custom" prefix so the four labels form a parallel set; the "Slash
        commands" sub-label still disambiguates from shell/CLI commands.

        Pin the command-label values free of the dropped prefixes so a future
        edit can't reintroduce the asymmetry."""
        command_label_keys = [
            "settings.nav.ctx_commands",
            "settings.ctx.commands_title",
            "settings.ctx.commands_phase_title",
            "settings.ctx.type_names.commands",
            "settings.ctx.type_names_singular.commands",
            "settings.ctx.commands_add_project_tooltip",
            "settings.ctx.commands_add_project_aria",
            "settings.ctx.commands_create_tooltip",
            "settings.ctx.commands_create_aria",
            "settings.ctx.commands_import_tooltip",
            "settings.ctx.commands_import_aria",
            "settings.ctx.commands_sync_tooltip",
            "settings.ctx.commands_sync_aria",
        ]
        leaks: list[str] = []
        for key in command_label_keys:
            assert key in en, f"en.json missing command-label key: {key}"
            assert key in ko, f"ko.json missing command-label key: {key}"
            if "custom" in en[key].lower():
                leaks.append(f"  en {key}: still says 'custom' — {en[key]!r}")
            for token in ("커스텀", "사용자 정의"):
                if token in ko[key]:
                    leaks.append(f"  ko {key}: still says '{token}' — {ko[key]!r}")
        assert not leaks, (
            "#1352 command labels must be adjective-free (Command/명령어), "
            "not Custom Command/커스텀·사용자 정의 명령어:\n" + "\n".join(leaks)
        )

    def test_ctx_nav_sub_glossary_consistency(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """#1352 label glossary, nav sub-labels: two first-time-user defects.

        (1) ``ctx_agents_sub`` said "Specialized agents" / "전문 에이전트" while
        every other surface for this type — the nav label, title, type_names, and
        ``agents_desc`` ("Specialized subagents …") — uses the settled glossary
        term "subagent" / "서브에이전트". Pin the sub-label onto that term so the
        type reads consistently.

        (2) ``ctx_wiki_sub`` carries the undefined term "canonical" (and ko had it
        phonetically transliterated to the meaningless "캐노니컬", off-glossary
        from the wiki panel's "Canonical 원본"). "canonical" is a real product
        term (ADR-0008, ``mm wiki``, the in-browser editor), so rather than drop
        it we *define* it: a ``ctx_wiki_tip`` title on the wiki nav button. Pin
        the tip key + its wiring + the ko de-transliteration, plus the agents
        nav-sub inline HTML default (the renamed term must not stay stale in the
        pre-hydration fallback)."""
        leaks: list[str] = []

        # (1) agents sub-label must use the "subagent" glossary term.
        for key in ("settings.nav.ctx_agents_sub",):
            assert key in en, f"en.json missing nav key: {key}"
            assert key in ko, f"ko.json missing nav key: {key}"
            if "subagent" not in en[key].lower():
                leaks.append(f"  en {key}: must say 'subagent' — {en[key]!r}")
            if "서브에이전트" not in ko[key]:
                leaks.append(f"  ko {key}: must say '서브에이전트' — {ko[key]!r}")

        # (2) "canonical" must be defined via the wiki nav tooltip, and ko must
        # not re-introduce the "캐노니컬" transliteration.
        tip_key = "settings.nav.ctx_wiki_tip"
        assert tip_key in en, f"en.json missing canonical-definition key: {tip_key}"
        assert tip_key in ko, f"ko.json missing canonical-definition key: {tip_key}"
        if "canonical" not in en[tip_key].lower():
            leaks.append(f"  en {tip_key}: must define 'canonical' — {en[tip_key]!r}")
        if "Canonical" not in ko[tip_key]:
            leaks.append(f"  ko {tip_key}: must define 'Canonical' — {ko[tip_key]!r}")
        if "캐노니컬" in ko["settings.nav.ctx_wiki_sub"]:
            leaks.append(
                "  ko settings.nav.ctx_wiki_sub: drop the '캐노니컬' transliteration"
                f" — {ko['settings.nav.ctx_wiki_sub']!r}"
            )

        # index.html pre-hydration inline defaults must match their en values
        # (the i18n 3-fallback-layer lesson — a stale inline default is what the
        # user sees before the locale JSON loads, or if the fetch fails):
        #   - the agents nav-sub text (renamed agents -> subagents), and
        #   - the wiki nav button's tooltip wiring + its title= default.
        index_html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        agents_sub = en["settings.nav.ctx_agents_sub"]
        if f'data-i18n="settings.nav.ctx_agents_sub">{agents_sub}</span>' not in index_html:
            leaks.append(
                "  index.html: ctx_agents_sub inline default is stale —"
                " must match en['settings.nav.ctx_agents_sub']"
            )
        if f'data-i18n-title="{tip_key}"' not in index_html:
            leaks.append(f"  index.html: wiki nav button must wire data-i18n-title={tip_key!r}")
        if f'title="{en[tip_key]}"' not in index_html:
            leaks.append(
                "  index.html: wiki nav button's inline title= default is stale —"
                f" must match en[{tip_key!r}]"
            )

        # (3) The wiki-surface prose (desc + hints) names the same artifact type,
        # so it must use the settled "subagent" / "서브에이전트" term too — ``ko``
        # already did, ``en`` lagged on a bare "agents". ``\bagents?\b`` matches a
        # standalone "agent(s)" but not "subagent(s)" (no word boundary mid-word),
        # so this catches the straggler without a fragile denylist.
        wiki_prose_keys = [
            "settings.ctx.wiki_desc",
            "settings.ctx.wiki_no_assets_hint",
            "settings.ctx.wiki_canonical_hint",
        ]
        bare_agent = re.compile(r"\bagents?\b", re.IGNORECASE)
        for key in wiki_prose_keys:
            assert key in en, f"en.json missing wiki key: {key}"
            assert key in ko, f"ko.json missing wiki key: {key}"
            if bare_agent.search(en[key]):
                leaks.append(f"  en {key}: bare 'agent(s)' — use 'subagent' — {en[key]!r}")
            if bare_agent.search(ko[key]):
                leaks.append(f"  ko {key}: bare 'agent(s)' — use 'subagent' — {ko[key]!r}")
        # wiki_desc has an index.html inline default; pin it to the en value so the
        # pre-hydration fallback carries the same term (and can't silently re-drift).
        wiki_desc = en["settings.ctx.wiki_desc"]
        if f'data-i18n="settings.ctx.wiki_desc">{wiki_desc}</p>' not in index_html:
            leaks.append("  index.html: wiki_desc inline default is stale — must match en value")

        assert not leaks, (
            "#1352 label glossary: agents/wiki prose must say subagent/서브에이전트 "
            "and the wiki nav must define 'canonical':\n" + "\n".join(leaks)
        )

    def test_wiki_copy_separates_global_wiki_from_user_store(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Wiki copy must not collapse the host-global wiki with ~/.memtomem.

        The wiki is a separate git library that projects explicitly snapshot
        from; ~/.memtomem remains the user store/config root and user-tier
        canonical location. Keep the distinction visible in the panel copy and
        the install action hint.
        """
        missing: list[str] = []

        en_desc = en["settings.ctx.wiki_desc"]
        if "~/.memtomem-wiki" not in en_desc or "separate git library" not in en_desc:
            missing.append(f"  en wiki_desc must frame ~/.memtomem-wiki as separate: {en_desc!r}")
        if "current project's .memtomem/ store" not in en_desc:
            missing.append(
                f"  en wiki_desc must name the project snapshot destination: {en_desc!r}"
            )

        ko_desc = ko["settings.ctx.wiki_desc"]
        if "~/.memtomem-wiki" not in ko_desc or "분리된 git 라이브러리" not in ko_desc:
            missing.append(f"  ko wiki_desc must frame ~/.memtomem-wiki as separate: {ko_desc!r}")
        if "현재 프로젝트의 .memtomem/ 저장소" not in ko_desc:
            missing.append(
                f"  ko wiki_desc must name the project snapshot destination: {ko_desc!r}"
            )

        for lang, text in (
            ("en", en["settings.ctx.wiki_install_hint"]),
            ("ko", ko["settings.ctx.wiki_install_hint"]),
        ):
            for token in ("~/.memtomem-wiki", "~/.memtomem/config.json", "~/.memtomem/<artifact>/"):
                if token not in text:
                    missing.append(f"  {lang} wiki_install_hint missing {token!r}: {text!r}")

        # Drawing the boundary must not reach for the purged residency word: the
        # ADR-0026 / #1352 de-jargon campaign removed "tier"/"계층"/"티어" from
        # user-facing copy and #1450 said not to regress it. These wiki keys are
        # NOT in ``test_ctx_storage_vocab_surface_split``'s ``artifact_keys``, so
        # without this pin "user tier" can (and did) slip back in silently. The
        # user-residency concept surfaces as "user-level" / "사용자 레벨" instead.
        for lang, text in (
            ("en", en["settings.ctx.wiki_desc"]),
            ("en", en["settings.ctx.wiki_install_hint"]),
            ("ko", ko["settings.ctx.wiki_desc"]),
            ("ko", ko["settings.ctx.wiki_install_hint"]),
        ):
            purged = [w for w in ("tier", "계층", "티어") if w in text.lower()]
            if purged:
                missing.append(f"  {lang} wiki copy reintroduced purged {purged}: {text!r}")

        assert not missing, (
            "Wiki copy must distinguish the global wiki from ~/.memtomem settings/user-level "
            "storage without reintroducing purged 'tier' jargon:\n" + "\n".join(missing)
        )

    def test_ctx_overview_desc_dejargoned_with_cta(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """#1352 overview/empty-state copy: the always-visible Context Gateway
        blurb greeted a first-time user with the jargon "agent runtime artifacts"
        / "에이전트 런타임 아티팩트" and offered no next step. Replace the jargon with
        plain "everything it manages" wording and add a "pick a section in the
        sidebar" first action, so it does the why/next job before the
        (dismissible) ``primer`` help-bar.

        This complements — and must not collide with — the deliberate
        ``test_q_pr2_overview_desc_is_tier_agnostic`` contract (Q-PR2 Drift-3):
        the desc renders unconditionally as the tile set evolves, so it must NOT
        enumerate tile names. So this guard pins the de-jargon + CTA only, and
        leaves tile-agnosticism to that test — do not assert any tile name here.

        Pins the index.html inline default too (the i18n 3-fallback-layer lesson:
        the inline text is what renders before the locale JSON loads)."""
        key = "settings.ctx.overview_desc"
        assert key in en and key in ko, f"missing {key}"
        en_val, ko_val = en[key], ko[key]
        index_html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        leaks: list[str] = []

        # No "agent runtime artifacts" jargon (the first-run complaint).
        if "agent runtime artifact" in en_val.lower():
            leaks.append(f"  en {key}: still says 'agent runtime artifacts' — {en_val!r}")
        if "에이전트 런타임 아티팩트" in ko_val:
            leaks.append(f"  ko {key}: still says '에이전트 런타임 아티팩트' — {ko_val!r}")

        # Offers a concrete next action (orient to the sidebar).
        if "sidebar" not in en_val.lower():
            leaks.append(f"  en {key}: must point at a first action (sidebar) — {en_val!r}")
        if "사이드바" not in ko_val:
            leaks.append(f"  ko {key}: must point at a first action (사이드바) — {ko_val!r}")

        # Inline default must match en (pre-hydration fallback).
        if f">{en_val}</p>" not in index_html:
            leaks.append(
                "  index.html: overview_desc inline default is stale — must match en value"
            )

        assert not leaks, (
            "#1352 overview_desc must drop 'agent runtime artifacts' jargon and "
            "add a sidebar CTA (staying tile-agnostic):\n" + "\n".join(leaks)
        )

    def test_ctx_static_helptip_icons_have_accessible_name(self, en: dict[str, str]) -> None:
        """#1352 a11y (item 13): the Context Gateway help-tip "i" icons carry
        ``role="img"`` + ``tabindex="0"``, so each needs an accessible name. The
        status-legend tip in the overview header used ``data-help-i18n`` alone —
        i18n.js does set its ``aria-label`` at runtime from the key, but until the
        locale JSON loads the icon is a nameless focusable ``role="img"``. Every
        other static help-tip already ships a static ``aria-label`` fallback; this
        pins that none ship nameless, and that the status-legend tip's fallback
        matches its en value (the i18n 3-fallback-layer lesson).

        The broader item-13 surface — tier controls, status badges, dialogs, and
        toasts (per-element role, banner-heading-only alert) — was already
        satisfied by #1315 and the ctx a11y conventions; this closes the one
        residual pre-hydration gap rather than re-doing covered ground."""
        index_html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        leaks: list[str] = []

        # Every static help-tip rendered as role="img" must carry an accessible
        # name in the markup (not only via runtime JS).
        for match in re.finditer(r'<span\b[^>]*class="help-tip"[^>]*>', index_html):
            tag = match.group(0)
            if 'role="img"' in tag and 'aria-label="' not in tag:
                leaks.append(f"  help-tip role=img with no static aria-label: {tag}")

        # The status-legend tip's static fallback must match its en value.
        legend = en["settings.ctx.status_legend"]
        if f'aria-label="{legend}"' not in index_html:
            leaks.append(
                "  index.html: status-legend help-tip aria-label fallback is stale — "
                "must match en['settings.ctx.status_legend']"
            )

        assert not leaks, (
            "#1352 a11y: every static role=img help-tip needs an aria-label, and "
            "the status-legend fallback must match en:\n" + "\n".join(leaks)
        )

    def test_command_palette_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The Cmd+K command palette labels (#1026) — nav/settings/action
        commands, group headers, the open-source label, and the empty state —
        must all come from ``cmd.*`` locale keys, with ``cmd.open_source``
        keeping its ``{name}`` placeholder."""
        required = {
            "cmd.group.navigation": set(),
            "cmd.group.settings": set(),
            "cmd.group.actions": set(),
            "cmd.group.recent_sources": set(),
            "cmd.nav.home": set(),
            "cmd.nav.search": set(),
            "cmd.nav.sources": set(),
            "cmd.nav.index": set(),
            "cmd.nav.tags": set(),
            "cmd.nav.timeline": set(),
            "cmd.nav.settings": set(),
            "cmd.open.config": set(),
            "cmd.open.dedup": set(),
            "cmd.open.export_import": set(),
            "cmd.action.focus_search": set(),
            "cmd.action.toggle_theme": set(),
            "cmd.action.keyboard_shortcuts": set(),
            "cmd.open_source": {"name"},
            "cmd.no_match": set(),
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Command-palette keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Command-palette keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Command-palette placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_command_palette(self) -> None:
        """``settings-namespaces.js`` ``_buildCommands()`` / ``_renderCmdList()``
        must not rebuild the palette labels (#1026) as English literals."""
        text = (_STATIC_JS_DIR / "settings-namespaces.js").read_text(encoding="utf-8")
        forbidden = [
            "label: 'Go to Home'",
            "label: 'Open Config'",
            "label: 'Focus Search'",
            "label: 'Toggle Theme'",
            "group: 'Navigation'",
            "group: 'Recent Sources'",
            "`Open ${basename(s.path)}`",
            "No matching commands",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #1026 command-palette literals in settings-namespaces.js: {bad}. "
            "Use the cmd.* locale keys via t(...) instead."
        )

    def test_dedup_results_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The Dedup scan results area (#1025) — empty/timeout/error/no-result
        states, the candidate summary (pluralized), and the row badges /
        buttons / chunk labels / line ranges — must route through
        ``settings.dedup.*`` keys with their interpolation placeholders."""
        required = {
            "settings.dedup.scan_timeout": set(),
            "settings.dedup.scan_error": {"error"},
            "settings.dedup.scan_failed": set(),
            "settings.dedup.no_results": {"threshold"},
            "settings.dedup.summary_one": {"count"},
            "settings.dedup.summary_other": {"count"},
            "settings.dedup.omitted_one": {"count"},
            "settings.dedup.omitted_other": {"count"},
            "settings.dedup.badge_exact": set(),
            "settings.dedup.keep_a": set(),
            "settings.dedup.keep_a_title": set(),
            "settings.dedup.keep_b": set(),
            "settings.dedup.keep_b_title": set(),
            "settings.dedup.skip": set(),
            "settings.dedup.chunk_a_label": set(),
            "settings.dedup.chunk_b_label": set(),
            "settings.dedup.lines": {"start", "end"},
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Dedup keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Dedup keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Dedup placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_dedup_results(self) -> None:
        """``settings-maintenance.js`` dedup rendering must not rebuild its
        result strings (#1025) as English literals."""
        text = (_STATIC_JS_DIR / "settings-maintenance.js").read_text(encoding="utf-8")
        forbidden = [
            "'Scan timed out (120 s). Try a smaller Max Scan.'",
            "'Scan error: '",
            "No duplicates found (threshold=",
            "candidate pair${candidates.length",
            ">Exact</span>",
            ">Keep A</button>",
            ">Keep B</button>",
            ">Skip</button>",
            "A — keep candidate",
            "B — duplicate candidate",
            "lines ${c.chunk_a",
        ]
        bad = [s for s in forbidden if s in text]
        assert not bad, (
            f"Found re-introduced #1025 dedup-result literals in settings-maintenance.js: {bad}. "
            "Use the settings.dedup.* locale keys via t(...) instead."
        )

    def test_named_html_offenders_have_i18n(self) -> None:
        """``index.html`` elements claimed by #698 must carry ``data-i18n``
        bindings. These IDs displayed English-only fallback text before the
        fix; the bindings let ``applyDOM()`` swap them at language change."""
        html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        required = [
            ("stat-chunks", 'data-i18n="header.stat_chunks"'),
            ("stat-sources", 'data-i18n="header.stat_sources"'),
            ("adv-toggle", 'data-i18n="search.adv_advanced"'),
            ("adv-toggle", 'data-i18n-title="search.adv_title"'),
            ("bulk-delete-btn", 'data-i18n="search.bulk_delete"'),
        ]
        bad: list[str] = []
        for el_id, must_have in required:
            tag_re = re.compile(rf'<[^>]*\bid="{re.escape(el_id)}"[^>]*>')
            m = tag_re.search(html)
            if not m:
                bad.append(f"  id={el_id!r} missing from index.html")
                continue
            if must_have not in m.group(0):
                bad.append(f"  id={el_id!r} missing attribute: {must_have}")
        assert not bad, (
            "index.html elements named in #698 missing required i18n bindings:\n" + "\n".join(bad)
        )

    def test_search_filter_title_fallbacks_match_the_shipped_copy(self, en: dict[str, str]) -> None:
        """A control's inline ``title`` is what a visitor reads until the
        locale fetch lands — and what they keep reading if it fails. The
        sibling filters keep it byte-identical to the key they bind, so a
        drifting fallback shows one control's private wording (here, ADR
        jargon) where every other control shows the shipped copy."""
        html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        bad: list[str] = []
        for el_id, key in (
            ("ns-filter", "search.ns_filter_title"),
            ("scope-filter", "search.scope_filter_title"),
            ("chunk-type-filter", "search.type_filter_title"),
        ):
            tag_re = re.compile(rf'<[^>]*\bid="{re.escape(el_id)}"[^>]*>')
            m = tag_re.search(html)
            if not m:
                bad.append(f"  id={el_id!r} missing from index.html")
                continue
            tag = m.group(0)
            if f'data-i18n-title="{key}"' not in tag:
                bad.append(f"  id={el_id!r} must bind data-i18n-title={key!r}")
                continue
            title = re.search(r'\stitle="([^"]*)"', tag)
            if title is None:
                bad.append(f"  id={el_id!r} has no inline title fallback")
                continue
            if title.group(1) != en[key]:
                bad.append(f"  id={el_id!r} fallback {title.group(1)!r} != {key} {en[key]!r}")
        assert not bad, (
            "search filter title fallbacks drifted from their locale strings:\n" + "\n".join(bad)
        )

    def test_home_quick_actions_describe_navigation_flow(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Home Quick Actions (#989) mostly navigate or prepare forms."""
        html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        js = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        ids = ["search", "index", "reindex", "export", "dedup", "tags"]
        bad: list[str] = []

        for action in ids:
            el_id = f"home-{action}-btn"
            tag_re = re.compile(rf'<button[^>]*\bid="{re.escape(el_id)}"[^>]*>')
            m = tag_re.search(html)
            if not m:
                bad.append(f"  id={el_id!r} missing from index.html")
                continue
            tag = m.group(0)
            for attr in [
                f'data-i18n="home.action.{action}"',
                f'data-i18n-title="home.action.{action}_title"',
            ]:
                if attr not in tag:
                    bad.append(f"  id={el_id!r} missing attribute: {attr}")
            # The visible label is the accessible name (WCAG 2.5.3 Label in
            # Name); the longer ``_title`` text stays a tooltip/description.
            if "aria-label" in tag:
                bad.append(f"  id={el_id!r} must not override its visible label with aria-label")

        for locale_name, locale in [("en", en), ("ko", ko)]:
            for action in ids:
                label = locale[f"home.action.{action}"]
                title = locale[f"home.action.{action}_title"]
                # Emoji-prefix guard: leading char must be word/space or a Hangul
                # syllable. Rejects 🔍/📥/🧹/… that drifted in pre-#989.
                if re.match(r"^[^\w\s가-힣]", label):
                    bad.append(f"  {locale_name}: home.action.{action} still starts with an icon")
                if locale_name == "en" and action in {"reindex", "dedup"}:
                    if "does not start" not in title.lower():
                        bad.append(
                            f"  {locale_name}: home.action.{action}_title must say it does not start"
                        )

        assert en["home.action.reindex"] == "Prepare Full Re-index"
        assert en["home.action.export"] == "Open Export"
        assert en["home.action.dedup"] == "Open Dedup Scan"
        assert "switchSettingsSection('export')" in js
        assert "switchSettingsSection('dedup')" in js
        # Negative pin: the pre-#989 brittle `.settings-nav-btn?.click()` poke
        # must not return — `switchSettingsSection(...)` is the public router.
        assert '.settings-nav-btn[data-section="export"]\')?.click()' not in js
        assert '.settings-nav-btn[data-section="dedup"]\')?.click()' not in js
        for key in [
            "toast.quick_action.open_search",
            "toast.quick_action.open_index",
            "toast.quick_action.reindex_ready",
            "toast.quick_action.open_export",
            "toast.quick_action.open_dedup",
            "toast.quick_action.open_tags",
        ]:
            assert key in js
            assert key in en
            assert key in ko

        assert not bad, "Home Quick Actions i18n/a11y drift:\n" + "\n".join(bad)

    def test_issue_990_home_strings_are_localized(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Home dashboard JS-owned empty/error/health strings must use i18n.

        These strings are not reached by ``data-i18n`` because ``app.js``
        writes them via ``innerHTML`` after API calls complete.
        """
        required = {
            "home.state.loading",
            "home.state.load_failed",
            "home.state.no_files_indexed",
            "home.state.no_data",
            "home.state.no_namespaces",
            "home.state.no_sources_title",
            "home.state.no_sources_hint",
            "home.state.no_pinned",
            "home.source_chunks_one",
            "home.source_chunks_other",
            "home.health.embedding",
            "home.health.dimension",
            "home.health.storage",
            "home.health.last_indexed",
            "home.health.never",
            "home.health.unknown",
            "home.pin.unpin_title",
        }
        assert not (required - set(en)), (
            f"#990 keys missing from en.json: {sorted(required - set(en))}"
        )
        assert not (required - set(ko)), (
            f"#990 keys missing from ko.json: {sorted(required - set(ko))}"
        )

        app = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        home_start = app.index("// Home Dashboard (D3)")
        home_end = app.index("// C. Quick Search from Home", home_start)
        home_js = app[home_start:home_end]
        for key in required:
            assert f"t('{key}" in app or f'"{key}"' in app or f"'{key}'" in app, (
                f"#990 key {key!r} is present in locales but not wired in app.js"
            )

        forbidden = [
            "No files indexed",
            "No data",
            "No namespaces",
            "No sources indexed yet",
            "Add files from the Index tab",
            "No pinned chunks yet",
            ">Embedding<",
            ">Dimension<",
            ">Storage<",
            ">Last Indexed<",
            "'Never'",
            '"Never"',
            " chunks</span>",
        ]
        bad = [literal for literal in forbidden if literal in home_js]
        assert not bad, "#990 Home literals reintroduced in app.js: " + ", ".join(bad)

    def test_issue_990_home_sources_fallback_is_not_mojibake(self) -> None:
        html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        tag_re = re.compile(r'<div[^>]*\bid="home-sources"[^>]*>(.*?)</div>')
        match = tag_re.search(html)
        assert match, "id='home-sources' missing from index.html"
        fallback = match.group(1)
        assert "�" not in fallback, "home-sources fallback must not contain mojibake"
        assert fallback == "—", f"home-sources fallback should be an em dash, got {fallback!r}"

    def test_issue_775_settings_badge_keys_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Settings overview badge i18n keys (#775). The wire statuses that
        ``context_overview`` (``web/routes/context_gateway.py``) actually
        emits for the ``settings`` slot are ``in_sync`` / ``out_of_sync`` /
        ``error`` — collapsed from ``diff_settings`` results. Each must have
        a ``settings.hooks.badge_*`` entry in both locales so the badge
        renders localized text instead of falling back to
        ``status.replace('_', ' ')``."""
        required = {
            "settings.hooks.badge_in_sync",
            "settings.hooks.badge_out_of_sync",
            "settings.hooks.badge_error",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"#775 keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"#775 keys missing from ko.json: {sorted(missing_ko)}"

    def test_issue_775_js_routes_through_t(self) -> None:
        """``context-gateway.js`` settings overview branch must look up the
        badge text via the ``_SETTINGS_STATUS_I18N`` map AND wrap the result
        in ``t()``, not emit ``d.status.replace('_', ' ')`` directly. The
        bug was the unconditional ``replace`` — guard the full
        ``key ? t(key) : <fallback>`` shape so a regression that drops the
        ``t()`` wrap or hardcodes a string still trips the test."""
        text = ctx_gateway_js_text()
        assert "_SETTINGS_STATUS_I18N" in text, (
            "context-gateway.js missing _SETTINGS_STATUS_I18N map (#775)"
        )
        # Two-pronged check: the lookup expression AND the t() wrap. The
        # bug Codex flagged was that a regression could keep the lookup
        # but drop ``t()`` — render ``key`` directly and emit a raw i18n
        # key into the badge. Asserting ``t(key)`` separately catches
        # that. Both substrings are unique enough in this file (verified
        # via grep) to act as load-bearing markers.
        assert "_SETTINGS_STATUS_I18N[d.status]" in text, (
            "context-gateway.js settings branch must look up status via "
            "_SETTINGS_STATUS_I18N[d.status] (#775)"
        )
        assert "t(key)" in text, (
            "context-gateway.js settings branch must wrap the lookup "
            "result in t(key) — dropping the t() wrap was the regression "
            "shape #775 was filed for"
        )

        # All emitted statuses must have a map entry so no live status
        # silently falls through to the raw ``replace('_', ' ')`` path.
        # Sourced from web/routes/context_gateway.py:context_overview.
        for status in ("in_sync", "out_of_sync", "error"):
            assert f"{status}:" in text, (
                f"_SETTINGS_STATUS_I18N missing entry for emitted status {status!r} (#775)"
            )

    def test_issue_774_sync_all_inspects_settings_body(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Sync All must inspect the Settings sync response body (#774).

        The route at ``/api/context/settings/sync`` returns HTTP 200 with
        ``{"results": [{"status": "needs_confirmation", ...}]}`` when the
        body's ``allow_host_writes`` defaults to false — the case for Sync
        All, which posts no body. ``resp.ok`` alone is therefore not
        enough to confirm the merge actually happened: before #774 the
        ``sync_success`` toast lied to the user even though
        ``~/.claude/settings.json`` was untouched. The fix branches on
        ``status === 'needs_confirmation'`` and surfaces partial-success
        with a one-tap navigation to the Settings panel.

        Symmetric pin per ``feedback_pin_invert_symmetric_assertion.md``:
        the partial-success branch (positive marker) is paired with the
        unconditional ``settings.ctx.sync_success`` for the negative case
        (still present so a regression that always toasts partial-success
        also fails). i18n keys for both locales are pinned to catch a
        rename.
        """
        # i18n keys exist in both locales.
        required = {
            "toast.sync_partial_settings_needs_confirmation",
            "toast.open_settings_action",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"#774 keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"#774 keys missing from ko.json: {sorted(missing_ko)}"

        # JS branches on the per-result status, not on resp.ok alone.
        text = ctx_gateway_js_text()
        assert "settingsResp.json()" in text, (
            "context-gateway.js Sync All must read the Settings sync "
            "response body — resp.ok alone hides ``needs_confirmation``"
        )
        assert "'needs_confirmation'" in text, (
            "context-gateway.js Sync All must branch on per-result "
            "``status === 'needs_confirmation'`` (#774)"
        )
        # Action button wires through to the Settings panel, not a dead
        # toast — the user has to be able to drive the host-write
        # confirmation from somewhere reachable.
        assert "switchSettingsSection('hooks-sync')" in text, (
            "context-gateway.js Sync All partial-success toast must "
            "expose a navigation action to the Settings panel (#774)"
        )
        # Inverted pin: the unconditional success branch must still
        # exist. A regression that universally toasts partial-success
        # would drop ``settings.ctx.sync_success`` from the Sync All
        # handler — fail loudly.
        assert "t('settings.ctx.sync_success')" in text, (
            "context-gateway.js Sync All lost its full-success branch — "
            "every Sync All would now toast partial-success (#774)"
        )

    def test_issue_799_sync_all_status_coverage(self) -> None:
        """Sync All must classify *every* non-``ok`` per-result status (#799).

        ``generate_all_settings`` returns one of five statuses per generator:
        ``ok`` / ``skipped`` / ``error`` / ``needs_confirmation`` / ``aborted``
        (see ``packages/memtomem/src/memtomem/context/settings.py``). #774
        added a branch for ``needs_confirmation`` only, leaving ``error``
        and ``aborted`` to fall through to the unconditional success
        toast — the same class of "resp.ok hides per-result failure" bug
        the parent issue closed for the host-write case. #799 widens the
        Sync All handler to surface ``error`` (error toast) and
        ``aborted`` (mtime_conflict warning) in their own classes.

        Symmetric pin per ``feedback_pin_invert_symmetric_assertion.md``:
        positive markers for each new branch + inverted assertion that
        the unconditional ``sync_success`` path is no longer reachable
        for ``error`` / ``aborted`` results. The pre-#799 shape only
        named ``'needs_confirmation'`` literal in the handler — pinning
        both ``'error'`` and ``'aborted'`` literals catches a regression
        that drops one branch back into the success fallthrough.
        """
        text = ctx_gateway_js_text()
        # Both new statuses are inspected.
        assert "'error'" in text and "firstWithStatus('error')" in text, (
            "context-gateway.js Sync All must classify ``status === 'error'`` "
            "as an error toast (#799)"
        )
        assert "firstWithStatus('aborted')" in text, (
            "context-gateway.js Sync All must classify ``status === 'aborted'`` "
            "as an mtime_conflict warning (#799)"
        )
        # Reuses existing toast keys rather than introducing duplicates —
        # the per-target Sync flow already surfaces these classes the
        # same way.
        # #1855: gateway-only key — the error branch now surfaces ``toast.push_failed``
        # instead; Hooks Sync still owns ``toast.sync_failed`` (see required-keys set above).
        assert "t('toast.push_failed'" in text, (
            "context-gateway.js Sync All ``error`` branch must reuse ``toast.push_failed`` (#799)"
        )
        assert "t('settings.ctx.mtime_conflict')" in text, (
            "context-gateway.js Sync All ``aborted`` branch must reuse "
            "``settings.ctx.mtime_conflict`` (#799)"
        )
        # Inverted pin: the success fallthrough must remain reachable —
        # only for the all-``ok``/``skipped`` case. ``test_issue_774_*``
        # already pins the literal; this assertion guards a regression
        # that *removes* the else branch in the new severity ladder.
        assert "showToast(t('settings.ctx.sync_success'))" in text, (
            "context-gateway.js Sync All lost its success fallthrough — "
            "the new severity ladder collapsed to a single branch (#799)"
        )

    def test_issue_698_new_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Locale keys introduced for #698 must exist in both files. The
        existing ``test_placeholder_parity`` will catch ``{count}`` /
        ``{exts}`` / ``{tokens}`` / ``{files}`` / ``{chunks}`` mismatches
        between en and ko, so no separate placeholder check is needed."""
        required = {
            "header.stat_chunks_count_one",
            "header.stat_chunks_count_other",
            "header.stat_sources_count_one",
            "header.stat_sources_count_other",
            "header.stat_files_chunks",
            "tags.empty_msg",
            "tags.empty_hint",
            "search.adv_advanced",
            "settings.config.hint_extensions",
            "settings.config.hint_max_chunk",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"#698 keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"#698 keys missing from ko.json: {sorted(missing_ko)}"

    def test_pr_2_leaf_relabel_pin(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Pin the post-PR-2 leaf-page copy + tooltip/aria keys.

        Sibling of #813 (sidebar relabel): each leaf page (Skills, Custom
        Commands, Subagents, Hooks) now uses task-oriented descriptions
        and per-button directional tooltip + aria-label keys. Symmetric
        assertion (positive marker + negative ``not in``) catches both
        rollbacks to the generic ``Manage X definitions`` copy and
        rename/drop of any of the 26 new tooltip/aria keys."""
        # Positive markers — canonical phrasing must be present (en + ko)
        assert "Reusable workflows" in en["settings.ctx.skills_desc"]
        assert "slash commands" in en["settings.ctx.commands_desc"]
        assert "Specialized subagents" in en["settings.ctx.agents_desc"]
        assert "Lifecycle hooks" in en["settings.hooks.desc"]
        assert "재사용 워크플로우" in ko["settings.ctx.skills_desc"]
        assert "슬래시 명령어" in ko["settings.ctx.commands_desc"]
        assert "전문 서브에이전트" in ko["settings.ctx.agents_desc"]
        assert "라이프사이클 훅" in ko["settings.hooks.desc"]
        # Negative markers — generic pre-PR-2 copy must be gone
        for key in (
            "settings.ctx.skills_desc",
            "settings.ctx.commands_desc",
            "settings.ctx.agents_desc",
        ):
            assert "Manage" not in en[key], f"{key} still uses pre-PR-2 'Manage X' phrasing"
            assert "fan them out" not in en[key], (
                f"{key} still uses pre-PR-2 'fan them out' phrasing"
            )
            assert "정의를 관리하고" not in ko[key], (
                f"{key} still uses pre-PR-2 KO '정의를 관리하고' phrasing"
            )
        assert "Sync Claude Code hooks" not in en["settings.hooks.desc"]
        # Tooltip + aria-label key existence (13 buttons × 2 attrs = 26 keys)
        required_keys = {
            "settings.hooks.sync_now_tooltip",
            "settings.hooks.sync_now_aria",
        }
        for leaf in ("skills", "commands", "agents"):
            for action in ("add_project", "create", "import", "sync"):
                required_keys.add(f"settings.ctx.{leaf}_{action}_tooltip")
                required_keys.add(f"settings.ctx.{leaf}_{action}_aria")
        missing_en = required_keys - set(en)
        missing_ko = required_keys - set(ko)
        assert not missing_en, f"PR-2 tooltip/aria keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"PR-2 tooltip/aria keys missing from ko.json: {sorted(missing_ko)}"

    def test_q_pr1_required_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Q-PR1 introduced new keys for the Context Gateway dashboard:

        * ``badge_empty`` — zero-state tile label (Bug-2).
        * ``status_parse_error`` — runtime badge label (Drift-4).
        * ``badge_error`` — own-namespace error label (Bug-3). Initially
          piggy-backed on ``settings.hooks.badge_error``; PR #824
          review pass-3 surfaced the cross-namespace coupling
          (``settings.ctx.*`` reading the hooks panel's translation
          values would silently drift if hooks ever relabels) and split
          it into a dedicated ctx key.

        And renamed the four ``detect``-named keys to ``refresh`` so the
        i18n surface matches the (already-Refresh) button copy (Drift-2).
        Pin them all."""
        required = {
            "settings.ctx.badge_empty",
            "settings.ctx.badge_error",
            "settings.ctx.status_parse_error",
            "settings.ctx.parse_error_hint",
            "settings.ctx.refresh",
            "settings.ctx.refresh_tooltip",
            "settings.ctx.refresh_aria",
            "toast.refresh_complete",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"Q-PR1 keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Q-PR1 keys missing from ko.json: {sorted(missing_ko)}"

    def test_context_portal_pr5_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """PR5 keys for per-CLI runtimes and guides."""
        required = {
            "settings.ctx.runtime_uninstalled_tooltip",
            "settings.ctx.runtime_installed_tooltip",
            "settings.ctx.runtime_registered_tooltip",
            "settings.ctx.install_guide_title",
            "settings.ctx.copied",
            "settings.ctx.guide_claude_desc",
            "settings.ctx.guide_claude_note",
            "settings.ctx.guide_antigravity_desc",
            "settings.ctx.guide_antigravity_cli",
            "settings.ctx.guide_antigravity_cli_desc",
            "settings.ctx.guide_codex_desc",
            "settings.ctx.guide_kimi_desc",
            "settings.ctx.copy",
            "settings.ctx.filter_label",
            "settings.ctx.filter_all",
            "settings.ctx.runtime_not_installed",
            "settings.ctx.runtime_error_tooltip",
            "settings.ctx.install_guide_ok",
            "settings.ctx.install_guide_close_aria",
        }
        missing_en = required - set(en)
        missing_ko = required - set(ko)
        assert not missing_en, f"PR5 keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"PR5 keys missing from ko.json: {sorted(missing_ko)}"

    def test_issue_1349_portal_empty_state_keys(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """The Projects portal empty state names its real cause (#1349). The
        board can empty via the search box OR the runtime-filter chip, so the
        render path needs a key per cause with placeholders intact — and a
        no-filter fallback that carries no ``{query}`` so a blank query can
        never render the pre-#1349 literal empty quotes."""
        required = {
            "settings.ctx.portal_no_match": {"query"},
            "settings.ctx.portal_no_runtime_match": {"runtime"},
            "settings.ctx.portal_no_match_filtered": {"query", "runtime"},
            "settings.ctx.portal_no_projects": set(),
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, (
            f"#1349 portal empty-state keys missing from en.json: {sorted(missing_en)}"
        )
        assert not missing_ko, (
            f"#1349 portal empty-state keys missing from ko.json: {sorted(missing_ko)}"
        )
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "#1349 portal empty-state placeholder drift:\n" + "\n".join(bad_ph)

    def test_issue_1349_portal_empty_state_branches_on_filter(self) -> None:
        """``context-portal.js`` ``_ctxPortalRenderRows`` must branch the empty
        state on the runtime filter, not interpolate the (possibly blank) search
        query unconditionally (#1349). Pin the runtime-cause keys at the call
        site so a regression back to the single ``portal_no_match`` shape fails."""
        text = (_STATIC_JS_DIR / "context-portal.js").read_text(encoding="utf-8")
        for key in (
            "settings.ctx.portal_no_runtime_match",
            "settings.ctx.portal_no_match_filtered",
            "settings.ctx.portal_no_projects",
        ):
            assert key in text, (
                f"context-portal.js empty state must route through '{key}' so a "
                "filter-only empty board names the filter instead of blank quotes (#1349)"
            )

    def test_q_pr1_no_legacy_detect_keys(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """The ``detect`` naming was an alias for what the handler always
        did — refresh the overview. Rename was a verbatim move (values
        unchanged); the legacy keys must not linger or a future caller
        could resurrect the inconsistency between button id, i18n, and
        toast copy."""
        legacy = {
            "settings.ctx.detect",
            "settings.ctx.detect_tooltip",
            "settings.ctx.detect_aria",
            "toast.detection_complete",
        }
        leftover_en = legacy & set(en)
        leftover_ko = legacy & set(ko)
        assert not leftover_en, f"Legacy detect keys still in en.json: {sorted(leftover_en)}"
        assert not leftover_ko, f"Legacy detect keys still in ko.json: {sorted(leftover_ko)}"

    def test_q_pr1_no_legacy_detect_in_ui_assets(self) -> None:
        """index.html and context-gateway.js must reference the renamed
        ``ctx-refresh-btn`` / ``settings.ctx.refresh*`` / ``toast.refresh_complete``
        symbols, not the legacy ``detect`` aliases. A drift between
        button id, i18n key, and toast key is exactly what Drift-2 was."""
        forbidden_patterns = [
            re.compile(r"\bctx-detect-btn\b"),
            re.compile(r"toast\.detection_complete\b"),
            re.compile(r"settings\.ctx\.detect(?:_tooltip|_aria)?\b(?!_)"),
        ]
        bad: list[str] = []
        # No path.exists() skip: a missing fragment name (#1517) must fail
        # loudly here rather than pass this guard vacuously.
        for name in ("index.html", *CTX_GATEWAY_JS_FILES):
            path = _STATIC_JS_DIR / name
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for pat in forbidden_patterns:
                    if pat.search(line):
                        bad.append(f"  {name}:{lineno}: {line.strip()}")
                        break
        assert not bad, (
            "Found legacy 'detect' references after Drift-2 rename — replace "
            "with ctx-refresh-btn / settings.ctx.refresh* / toast.refresh_complete:\n"
            + "\n".join(bad)
        )

    def test_q_pr1_overview_badge_routes_error_through_t(self) -> None:
        """Bug-3 fix: the ``d.error`` branch in ``loadCtxOverview``'s badge
        ladder used to assign a raw ``'Error'`` literal, leaking English
        copy into Korean UIs. The branch must now route through
        ``t('settings.ctx.badge_error')`` — own-namespace, after PR #824
        review pass-3 split it from ``settings.hooks.badge_error`` so
        the dashboard's translation surface doesn't reach across into
        the hooks panel's keys (where a future hooks relabel would
        silently drift the ctx text)."""
        text = ctx_gateway_js_text()
        m = re.search(
            r"if \(d\.error\) \{\s*\n(?:\s*//[^\n]*\n)*\s*badgeText = ([^;]+);",
            text,
        )
        assert m, "Could not locate the d.error branch in context-gateway.js loadCtxOverview"
        rhs = m.group(1).strip()
        assert "settings.ctx.badge_error" in rhs, (
            f"d.error branch must route through t('settings.ctx.badge_error'); got: {rhs!r}"
        )
        # Symmetric negative: the legacy hooks reach-across must not
        # creep back in. Distinct keys with similar values invite a
        # silent regression where a refactor "simplifies" two
        # almost-identical strings into one cross-namespace call.
        assert "settings.hooks.badge_error" not in rhs, (
            f"d.error branch must not cross into settings.hooks.* — "
            f"the dashboard owns its own badge_error key; got: {rhs!r}"
        )

    def test_q_pr1_overview_has_sequence_guard(self) -> None:
        """In-flight fetch race guard: ``loadCtxOverview`` must read +
        check a module-level sequence counter so a slow fetch from an
        earlier call cannot clobber the cards rendered by a later one.
        Lang toggles re-render from ``_ctxOverviewCache`` (#825) and do
        not fetch, but the cold-mount, Refresh button, and end-of-Sync-All
        paths can still race each other under rapid clicks; the guard
        protects all of those. The browser-side cache pin in
        ``test_context_gateway_overview.py`` covers the langchange path
        directly; this static check enforces the guard's structural
        invariants — counter + capture + bail-on-stale.

        Since #1194 / ADR-0021 §C the guard also pins the tier captured at
        entry (``requestedTier``) so a mid-fetch tier flip can't commit a
        project list fetched for one tier and render overview counts for
        another, and the shared projects-cache commit moved BEHIND the
        post-fetch guard (split helper). The guard returns therefore read
        ``seq !== _ctxOverviewSeq || requestedTier !== _ctxTargetScope`` —
        the regex below tolerates that optional tier-drift clause while
        still requiring the seq check, so removing the guard still fails."""
        text = ctx_gateway_js_text()
        assert "_ctxOverviewSeq" in text, (
            "missing _ctxOverviewSeq module counter — Bug-1 race guard"
        )
        assert re.search(r"const seq\s*=\s*\+\+_ctxOverviewSeq", text), (
            "loadCtxOverview must capture-and-bump _ctxOverviewSeq at entry"
        )
        # All THREE fetch-dependent paths must early-return when the captured
        # seq is stale (or, since #1194, the pinned tier drifted): the
        # intermediate projects-fetch guard (gates the shared-cache commit),
        # the success path (after innerHTML compute), and the catch path —
        # without the latter a late error overlay would clobber the cards
        # rendered by a newer toggle. The optional ``|| requestedTier ...``
        # clause is matched but not required so the bare seq form still counts.
        # Threshold tracks the path count exactly (``>= 3``, not ``>= 2``): with
        # three guards a looser ``>= 2`` would let a future drop of any single
        # guard — including the #1194 commit-gating one — slip through green.
        # #1286 added an optional ``_ctxIsAbortError(err) || `` prefix to the
        # catch-path guard (abort = a benign supersede) and switched the guard
        # returns to ``return false`` (the refresh-completion signal), so the seq
        # check is no longer the first operand nor always a bare ``return;``.
        # Anchor on ``seq !==`` preceded by ``if (`` or ``|| `` and tolerate
        # ``return false`` — still exactly three distinct guard sites.
        guards = re.findall(
            r"(?:if \(|\|\|\s*)seq !==\s*_ctxOverviewSeq(?:\s*\|\|[^)]*)?\)\s*return(?:\s+false)?;",
            text,
        )
        assert len(guards) >= 3, (
            f"expected sequence-guard returns in all three fetch-dependent paths "
            f"(intermediate-commit, success, catch), found {len(guards)}"
        )

    def test_q_pr1_langchange_listener_reloads_overview(self) -> None:
        """Bug-1 single-toggle pin: the ``langchange`` listener in
        context-gateway.js must re-render the inline-templated cards
        when the overview section is the active settings pane — and only
        then. After #825 the listener prefers ``_renderCtxOverview`` from
        ``_ctxOverviewCache`` (no fetch, no spinner flash) and falls back
        to ``loadCtxOverview`` only when the cache is empty (cold mount
        race / prior fetch error).

        ``#settings-ctx-overview`` always exists in the DOM regardless of
        which page the user is on; gating on mere element existence
        (``qs('ctx-overview-content')`` truthiness) would re-render on
        every language toggle from any page, not just the dashboard.
        The active-class gate matches ``switchSettingsSection``'s own
        ``section.classList.add('active')`` contract (app.js:1191).
        """
        text = ctx_gateway_js_text()
        body = _langchange_listener_body(text)
        # Cache-driven re-render path is the primary action; the
        # ``loadCtxOverview()`` cold-mount fallback covers the case when
        # the cache is empty (initial mount race or prior fetch error).
        # Both must be referenced inside the listener.
        assert "_renderCtxOverview(_ctxOverviewCache)" in body, (
            "langchange listener must re-render from _ctxOverviewCache directly "
            "(#825 — no fetch, no panelLoading flash on toggle)"
        )
        assert "loadCtxOverview()" in body, (
            "langchange listener must keep the loadCtxOverview() cold-mount "
            "fallback for when _ctxOverviewCache is null"
        )
        # Two-gate active check: both the main Settings tab
        # (``#tab-settings``) AND the Context Gateway settings sub-section
        # (``#settings-ctx-overview``) must carry ``.active`` before
        # reloading.
        #   * Section gate alone is insufficient: ``activateTab`` toggles
        #     panel-level ``.active`` + ``hidden`` but does not reach into
        #     sub-section classes, so leaving Settings for Search keeps
        #     the section's ``.active`` set and a toggle from Search
        #     would still hit /api/context/overview (PR #824 review P2).
        #   * Tab gate alone is insufficient: a user could be in Settings
        #     but viewing Hooks, where reloading the unmounted overview
        #     dashboard is wasted work.
        assert "tab-settings" in body, (
            "langchange listener must reference #tab-settings — "
            "without the main-tab gate, off-Settings toggles still fetch"
        )
        assert "settings-ctx-overview" in body, (
            "langchange listener must reference #settings-ctx-overview "
            "to gate the reload to the active pane"
        )
        # Counts: at least two ``classList.contains('active')`` calls (one
        # per gate). Quoting style matches the source — both single-quote
        # and double-quote forms accepted in case ruff reformats one day.
        active_calls = body.count("classList.contains('active')") + body.count(
            'classList.contains("active")'
        )
        assert active_calls >= 2, (
            f"langchange listener must check classList.contains('active') "
            f"on both #tab-settings and #settings-ctx-overview; found "
            f"{active_calls} call(s)"
        )

    def test_q_pr1_status_parse_error_mapped(self) -> None:
        """Drift-4: ``_ctxStatusLabel`` in context-gateway.js must map the
        ``'parse error'`` wire status to ``settings.ctx.status_parse_error``.
        Without this row ``_ctxStatusText`` falls back to the raw English
        wire string, defeating the whole status-label i18n surface for
        the runtime badges. The same module also defines ``_ctxStatusCls``
        which separately keys ``'parse error'`` (to a CSS class) — extract
        the label block first so the assertion targets the i18n map only."""
        text = ctx_gateway_js_text()
        block_match = re.search(
            r"const _ctxStatusLabel\s*=\s*\{(.+?)\};",
            text,
            re.DOTALL,
        )
        assert block_match, "Could not locate _ctxStatusLabel block in context-gateway.js"
        block = block_match.group(1)
        m = re.search(r"'parse error':\s*'([^']+)'", block)
        assert m, "Missing 'parse error' key in _ctxStatusLabel — Drift-4 regression"
        assert m.group(1) == "settings.ctx.status_parse_error", (
            f"'parse error' must map to settings.ctx.status_parse_error; got: {m.group(1)!r}"
        )

    def test_invalid_name_status_mapped(self) -> None:
        """#1229: ``_ctxStatusLabel`` must map the ``'invalid name'`` wire
        status (emitted by diff_agents/diff_commands/diff_skills for
        artifacts whose name fails validate_name) to
        ``settings.ctx.status_invalid_name`` — same shape as the Drift-4
        parse-error pin above; locale presence is covered by the en/ko
        parity gate."""
        text = ctx_gateway_js_text()
        block_match = re.search(
            r"const _ctxStatusLabel\s*=\s*\{(.+?)\};",
            text,
            re.DOTALL,
        )
        assert block_match, "Could not locate _ctxStatusLabel block in context-gateway.js"
        block = block_match.group(1)
        m = re.search(r"'invalid name':\s*'([^']+)'", block)
        assert m, "Missing 'invalid name' key in _ctxStatusLabel"
        assert m.group(1) == "settings.ctx.status_invalid_name", (
            f"'invalid name' must map to settings.ctx.status_invalid_name; got: {m.group(1)!r}"
        )

    def test_q_pr4_langchange_listener_branches_per_type(self) -> None:
        """Q-PR4 (#826): the langchange listener must extend its overview-only
        gating from PR #824 to also cover the three per-type list sections
        (``settings-ctx-skills`` / ``settings-ctx-commands`` /
        ``settings-ctx-agents``). Without per-section refresh, inline-``t()``
        regions in the list view (``_ctxScopeBadges``,
        ``_ctxRefreshSectionState``, ``renderRuntimeBadges``,
        ``renderImportResult``) stale on toggle until the next user action
        rebuilds the list — the same class of staleness PR #824 fixed for
        the overview cards.
        """
        text = ctx_gateway_js_text()
        body = _langchange_listener_body(text)
        # All three per-type sections must be referenced — using the
        # template literal ``settings-ctx-${type}`` is the canonical form,
        # but we accept literal strings too in case a refactor inlines them.
        for type_name in ("skills", "commands", "agents"):
            literal = f"settings-ctx-{type_name}"
            template_via_loop = "for (const type of ['skills'" in body and (
                "settings-ctx-${type}" in body
            )
            assert literal in body or template_via_loop, (
                f"langchange listener must reference {literal} (or iterate "
                f"['skills','commands','agents'] and template into "
                f"settings-ctx-${{type}})"
            )
        assert "loadCtxList(" in body, (
            "langchange listener must call loadCtxList() to rebuild the "
            "active per-type section's inline-t() regions"
        )

    def test_q_pr4_langchange_listener_routes_runtime_only_detail(self) -> None:
        """Q-PR4 (#826): if a detail pane is open at toggle time, the
        listener must route the re-mount through the *correct* loader.
        ``loadCtxDetail`` GETs the canonical file and 404s for runtime-only
        items; ``_ctxLoadRuntimeOnlyDetail`` uses the diff endpoint as
        preview source. Both must be reachable from the listener, gated by
        the ``runtimeOnly`` flag on ``_ctxCurrentDetail``.
        """
        text = ctx_gateway_js_text()
        body = _langchange_listener_body(text)
        assert "loadCtxDetail(" in body, (
            "langchange listener must call loadCtxDetail() to re-mount the canonical detail pane"
        )
        assert "_ctxLoadRuntimeOnlyDetail(" in body, (
            "langchange listener must call _ctxLoadRuntimeOnlyDetail() to "
            "re-mount runtime-only detail panes (otherwise they 404 into "
            "emptyState — review finding P2)"
        )
        assert "_ctxCurrentDetail" in body, (
            "langchange listener must read _ctxCurrentDetail to find the "
            "currently-open detail name + runtimeOnly flag"
        )
        assert "runtimeOnly" in body, (
            "langchange listener must branch on the runtimeOnly flag to "
            "choose between loadCtxDetail and _ctxLoadRuntimeOnlyDetail"
        )

    def test_q_pr4_langchange_listener_preserves_diff_tab(self) -> None:
        """Q-PR4 (#826): if the Diff tab is the active pane when language
        toggles, ``loadCtxDetail`` must be re-invoked with
        ``autoOpenDiff: true`` so ``_ctxLoadDiff`` runs and re-renders
        ``renderDroppedChips``. Without active-tab capture, the re-mount
        lands on the Canonical pane and the Diff content (including chips)
        stays stale until the user clicks Diff manually — review finding
        P1.
        """
        text = ctx_gateway_js_text()
        body = _langchange_listener_body(text)
        # Active-tab capture: must query for the .ctx-detail-tab[data-pane="diff"]
        # element and check whether it carries ``.active``.
        assert 'data-pane="diff"' in body or "data-pane='diff'" in body, (
            "langchange listener must locate the Diff tab via "
            '.ctx-detail-tab[data-pane="diff"] to capture active state'
        )
        assert ".active" in body, (
            "langchange listener must check the Diff tab's .active class "
            "before deciding autoOpenDiff"
        )
        assert "autoOpenDiff" in body, (
            "langchange listener must thread autoOpenDiff into loadCtxDetail() "
            "so the Diff pane loads (and renders dropped-chips) on re-mount"
        )

    def test_q_pr4_langchange_listener_clears_import_status(self) -> None:
        """Q-PR4 (#826): the post-Import status box (``ctx-${type}-status``)
        is rendered via inline ``t()`` in
        ``renderImportResult`` and would stale on toggle until the next
        Import or list reload. The listener clears it explicitly rather
        than caching the receipt — caching would resurrect a stale message
        in misleading form after navigation. Matches the
        ``statusEl.innerHTML = ''`` behavior at the top of ``loadCtxList``
        itself.
        """
        text = ctx_gateway_js_text()
        body = _langchange_listener_body(text)
        # The clear happens implicitly via ``loadCtxList`` (which clears
        # ``statusEl.innerHTML`` near its top). Pin both the call and the
        # absence of any caching of the import-result payload.
        assert "loadCtxList(" in body, (
            "langchange listener must invoke loadCtxList() — its existing "
            "statusEl.innerHTML='' at the top of the function clears the "
            "Import status receipt"
        )
        # Symmetric negative: no rerender-from-cache for import results.
        assert "renderImportResult" not in body, (
            "langchange listener must NOT cache + re-render Import receipts; "
            "the status box is ephemeral by design"
        )

    def test_q_pr4_loadCtxList_has_sequence_guard_all_sites(self) -> None:
        """Q-PR4 (#826) review finding P2: the ``_ctxListSeq`` race-guard
        must protect *every* stale-write site, not just the success path.
        A late-failing fetch from a previous toggle would otherwise paint
        ``emptyState`` over the latest list, and a late
        ``_loadScopeGroupItems`` response would clobber the rebuilt
        ``ctx-scope-items`` container or re-insert a stale runtime-only
        banner.

        Sites that need guards:
        * ``loadCtxList`` success path (post-await, before listEl.innerHTML)
        * ``loadCtxList`` catch path (before emptyState write)
        * ``_loadScopeGroupItems`` success path (post-await, before
          container.innerHTML + _ctxRefreshSectionState)
        * ``_loadScopeGroupItems`` catch path (before emptyState write)
        """
        text = ctx_gateway_js_text()
        assert "_ctxListSeq" in text, "missing _ctxListSeq module counter — Q-PR4 list race guard"
        assert re.search(r"const seq\s*=\s*\+\+_ctxListSeq\[type\]", text), (
            "loadCtxList must capture-and-bump _ctxListSeq[type] at entry"
        )
        # The bail check appears as ``if (seq !== _ctxListSeq[type]) return;``
        # at every stale-write site. We expect ≥ 4 occurrences total
        # (loadCtxList success + catch, _loadScopeGroupItems success + catch).
        # #1286 prefixed the two catch-path guards with ``_ctxIsAbortError(err) || ``
        # (abort = a benign supersede), so the seq check is no longer always the
        # first operand — match ``seq !==`` preceded by ``if (`` or ``|| ``.
        guards = re.findall(r"(?:if \(|\|\|\s*)seq !==\s*_ctxListSeq\[type\]\)\s*return;", text)
        assert len(guards) >= 4, (
            f"expected ≥4 _ctxListSeq guards (loadCtxList success+catch + "
            f"_loadScopeGroupItems success+catch); found {len(guards)}"
        )

    def test_q_pr4_listener_returns_after_overview_branch(self) -> None:
        """Q-PR4 (#826): the listener's overview branch must early-return
        so the per-type-list loop below does not double-fire. The Context
        Gateway sub-sections are mutually exclusive (one ``.active`` at a
        time per ``switchSettingsSection``), so falling through after the
        overview branch is wasted work — and would still be a correctness
        bug if a future refactor weakened the section-active invariant.
        """
        text = ctx_gateway_js_text()
        body = _langchange_listener_body(text)
        # Find the overview branch (settings-ctx-overview gate) and
        # confirm it ends with ``return;`` before the per-type loop.
        # Using a permissive regex to avoid coupling to brace placement.
        overview_idx = body.find("settings-ctx-overview")
        assert overview_idx >= 0, "overview branch missing"
        per_type_idx = body.find("for (const type of [")
        assert per_type_idx > overview_idx, "per-type loop must come after the overview branch"
        between = body[overview_idx:per_type_idx]
        assert "return" in between, (
            "overview branch must early-return before falling through to the per-type-list loop"
        )

    def test_q_pr4_langchange_listener_preserves_edit_buffer(self) -> None:
        """Review finding (P1, data-loss): when the user has the canonical
        detail open in Edit mode with an unsaved textarea buffer, the
        listener's ``loadCtxDetail`` re-issue would overwrite the textarea
        with fresh server content — silently discarding their work.

        The listener must (a) read ``#ctx-pane-edit`` visibility and
        ``#ctx-edit-content`` value before ``loadCtxList`` resets the
        DOM, (b) thread that buffer through to a post-``loadCtxDetail``
        re-apply step. This is distinct from the 409 ``_ctxStashDraft``
        path which only triggers on the conflict dialog, not on a normal
        language toggle.
        """
        text = ctx_gateway_js_text()
        # Slice from the listener's `addEventListener('langchange',` line
        # to the next "// -- " section comment header (or, defensively,
        # the next `// Sync All button` block which follows the listener).
        # See ``_langchange_listener_body`` for why this is a sentinel
        # slice rather than a lazy regex.
        body = _langchange_listener_body(text)
        # Must reference the edit-pane element + textarea so the dirty
        # buffer is captured before loadCtxList wipes it.
        assert "ctx-pane-edit" in body, (
            "langchange listener must read #ctx-pane-edit visibility to "
            "detect Edit mode and capture the dirty textarea buffer"
        )
        assert "ctx-edit-content" in body, (
            "langchange listener must read #ctx-edit-content (the textarea) "
            "to capture the user's unsaved buffer before re-mount"
        )
        # The capture+reapply pattern keys off ``loadCtxDetail`` returning
        # a Promise. The listener must thread a then(...) (or await) so
        # the buffer re-apply runs after the new detail HTML lands.
        assert ".then(" in body or "await loadCtxDetail" in body, (
            "langchange listener must wait for loadCtxDetail's Promise "
            "before re-applying the captured edit buffer (otherwise the "
            "re-apply targets the in-flight or wiped DOM)"
        )
        # Pre-toggle mtime must be captured *and* restored. ``loadCtxDetail``
        # overwrites ``detailEl.dataset.mtimeNs`` with the freshly-read
        # value, so without an explicit restore a post-toggle Save would
        # send the new mtime with the stale draft and the backend's 409
        # conflict gate (#763) would not fire — letting the user clobber
        # an external edit. The capture must reference ``dataset.mtimeNs``
        # *before* loadCtxList wipes it, and the restore must reference
        # it inside the post-loadCtxDetail then().
        assert "dataset.mtimeNs" in body, (
            "langchange listener must capture/restore detailEl.dataset.mtimeNs "
            "to preserve mtime conflict protection across the toggle "
            "(otherwise a concurrent on-disk edit gets silently overwritten)"
        )

    def test_q_pr4_detail_loaders_have_sequence_guard(self) -> None:
        """Review finding (P2): ``loadCtxDetail`` and
        ``_ctxLoadRuntimeOnlyDetail`` must guard their innerHTML writes
        with ``_ctxDetailSeq[type]``. Both paint the same ``detailEl``,
        so a stale fetch from a previous langchange / card-click can
        overwrite a fresher render — silently dropping a buffer the
        listener just rehydrated. Pin: per-type counter declared with
        all three keys; bumped at the entry of each loader; checked at
        the success and catch innerHTML write sites in both functions.
        """
        text = ctx_gateway_js_text()
        assert re.search(
            r"_ctxDetailSeq\s*=\s*\{[^}]*skills[^}]*commands[^}]*agents[^}]*\}",
            text,
        ), "missing _ctxDetailSeq counter with all three keys"
        assert re.search(r"const seq\s*=\s*\+\+_ctxDetailSeq\[type\]", text), (
            "loadCtxDetail / _ctxLoadRuntimeOnlyDetail must capture-and-bump "
            "_ctxDetailSeq[type] at entry"
        )
        # Both loaders write innerHTML in success + catch paths. Expect
        # at least 3 guards in loadCtxDetail (404 fast-path + success +
        # catch) and 2 in _ctxLoadRuntimeOnlyDetail (success + catch).
        # Cumulative ≥5 guards across the file.
        # #1286 prefixed the two catch-path guards with ``_ctxIsAbortError(err) || ``
        # (abort = a benign supersede), so the seq check is no longer always the
        # first operand — match ``seq !==`` preceded by ``if (`` or ``|| ``. The
        # ``seq != null && seq !==`` guards in _ctxLoadVersions stay excluded
        # (neither prefix matches), as before.
        guards = re.findall(r"(?:if \(|\|\|\s*)seq !==\s*_ctxDetailSeq\[type\]\)\s*return;", text)
        assert len(guards) >= 5, (
            f"expected ≥5 _ctxDetailSeq guards across loadCtxDetail and "
            f"_ctxLoadRuntimeOnlyDetail (success + catch sites in both, "
            f"plus the 404 fast-path); found {len(guards)}"
        )

    def test_q_pr4_listener_uses_pending_edit_module_stash(self) -> None:
        """Review finding (P2): edit-buffer preservation across rapid
        toggles requires a *module-level* stash, not a closure-local
        capture. With a closure capture, T2 (which finds an
        already-wiped DOM after T1's loadCtxList) yields ``null`` and
        T2's mount has no buffer to apply — silently dropped. The
        module-level ``_ctxPendingEdit`` carries forward; only the
        latest detail mount's ``.then()`` (gated by
        ``_ctxDetailSeq``) consumes it.
        """
        text = ctx_gateway_js_text()
        # Module-level declaration.
        assert re.search(r"^let _ctxPendingEdit\s*=\s*null;", text, re.MULTILINE), (
            "missing module-level _ctxPendingEdit declaration"
        )
        # Listener reads + writes the stash + clears after consumption.
        body = _langchange_listener_body(text)
        assert "_ctxPendingEdit = {" in body, (
            "listener must populate _ctxPendingEdit with the captured buffer"
        )
        assert "_ctxPendingEdit = null" in body, (
            "listener must clear _ctxPendingEdit after the latest mount "
            "applies it (otherwise a subsequent unrelated mount would "
            "stamp stale content into the new textarea)"
        )
        # The .then() bails when its captured detail seq has been
        # superseded — this is what gives the *latest* mount sole
        # authority to consume the stash.
        assert re.search(
            r"myDetailSeq\s*!==\s*_ctxDetailSeq\[type\]",
            body,
        ), (
            "listener .then() must compare its captured myDetailSeq to "
            "_ctxDetailSeq[type] so older mounts skip the buffer apply "
            "(otherwise an older .then() races a newer one for the DOM)"
        )

    def test_pending_edit_navigation_drop_guards_against_orphan_resurrect(
        self,
    ) -> None:
        """P2 review: a langchange-then-navigate sequence must not orphan
        the ``_ctxPendingEdit`` stash. The fix is a navigation-drop guard
        at the top of ``loadCtxDetail`` and ``_ctxLoadRuntimeOnlyDetail``
        — every mount initiated by a path other than the langchange
        listener clears the stash before the new mount paints. The
        langchange listener, which IS the intended consumer, opts back
        in via ``opts.preservePendingEdit: true``.

        Pinning here rather than via Playwright because the
        resurrection scenario takes 4–5 user-initiated DOM events to
        reproduce reliably and a static-source guard catches the
        regression at the line that introduces it.

        Five invariants together close both the resurrection race and
        the rapid-toggle preservation race:

        1+2. Both detail-mount entry points (canonical + runtime-only)
             accept ``opts = {}`` and start with the navigation-drop
             guard ``if (!opts.preservePendingEdit) _ctxPendingEdit = null;``.
        3+4. The langchange listener calls each entry point with
             ``preservePendingEdit: true`` so the listener's own
             re-mount cycle does not clear the stash that its
             ``.then()`` is about to consume.
        5.   The listener's post-mount ``.then()`` does NOT clear the
             stash on the seq-mismatch (supersede) bail. A rapid
             same-card retoggle (L1 superseded by L2) hands the stash
             to L2's ``.then()``; clearing on supersede would race
             against L2's apply.
        """
        text = ctx_gateway_js_text()

        # 1+2. Both entry points carry the guard.
        canonical_match = re.search(
            r"async\s+function\s+loadCtxDetail\s*\([^)]*opts\s*=\s*\{\}\s*\)\s*\{"
            r"(?:[^{}]|\{[^{}]*\})*?"
            r"if\s*\(\s*!\s*opts\.preservePendingEdit\s*\)\s*\{\s*"
            r"_ctxPendingEdit\s*=\s*null;\s*\}",
            text,
        )
        assert canonical_match, (
            "loadCtxDetail must drop _ctxPendingEdit at entry unless "
            "opts.preservePendingEdit is true — without the guard a "
            "langchange-then-navigate sequence orphans the stash and a "
            "future remount of the original card resurrects stale draft "
            "content (review P2)"
        )
        runtime_only_match = re.search(
            r"async\s+function\s+_ctxLoadRuntimeOnlyDetail\s*\([^)]*opts\s*=\s*\{\}\s*\)\s*\{"
            r"(?:[^{}]|\{[^{}]*\})*?"
            r"if\s*\(\s*!\s*opts\.preservePendingEdit\s*\)\s*\{\s*"
            r"_ctxPendingEdit\s*=\s*null;\s*\}",
            text,
        )
        assert runtime_only_match, (
            "_ctxLoadRuntimeOnlyDetail must mirror loadCtxDetail's "
            "navigation-drop guard. A user navigating from an edited "
            "canonical card to a runtime-only card otherwise leaves the "
            "stash live for a future remount of the original card."
        )

        # 3+4. Langchange listener opts both mounts in to preservation.
        body = _langchange_listener_body(text)

        canonical_call_match = re.search(
            r"loadCtxDetail\s*\(\s*type\s*,\s*openName\s*,\s*\{"
            r"(?:[^{}]|\{[^{}]*\})*?"
            r"preservePendingEdit\s*:\s*true",
            body,
        )
        assert canonical_call_match, (
            "langchange listener's canonical-detail call must pass "
            "preservePendingEdit: true. Without it the listener's own "
            "loadCtxDetail invocation clears the stash before its "
            ".then() can apply it (rapid-toggle regression)."
        )
        runtime_only_call_match = re.search(
            r"_ctxLoadRuntimeOnlyDetail\s*\(\s*type\s*,\s*openName\s*,"
            r"\s*detailEl\s*,\s*\{"
            r"(?:[^{}]|\{[^{}]*\})*?"
            r"preservePendingEdit\s*:\s*true",
            body,
        )
        assert runtime_only_call_match, (
            "langchange listener's runtime-only call must also pass "
            "preservePendingEdit: true — symmetric with the canonical "
            "path so a runtime-only-card retoggle preserves its buffer."
        )

        # 5. Supersede bail does NOT clear the stash.
        # The seq-mismatch branch must be a bare ``return;`` — any
        # stash-clear there would race against a rapid-toggle L2's
        # apply path. The navigation-drop guard at the loadCtxDetail
        # entry is the single source of orphan cleanup.
        supersede_match = re.search(
            r"if\s*\(\s*myDetailSeq\s*!==\s*_ctxDetailSeq\[type\]\s*\)\s*return;",
            body,
        )
        assert supersede_match, (
            "supersede branch in the langchange listener .then() must "
            "be a bare ``return;`` — clearing _ctxPendingEdit there "
            "would race against a rapid-toggle L2's apply path. The "
            "navigation-drop guard at loadCtxDetail entry is the "
            "single source of orphan cleanup."
        )

    def test_q_pr4_ctxCurrentDetail_carries_runtime_only_flag(self) -> None:
        """Q-PR4 (#826) review finding P2: ``_ctxCurrentDetail`` must carry
        a ``runtimeOnly`` flag so the langchange listener can route the
        re-mount through the correct loader. The flag is set at the two
        call-sites that mount a detail pane (``loadCtxDetail`` →
        ``runtimeOnly: false``; ``_ctxLoadRuntimeOnlyDetail`` →
        ``runtimeOnly: true``) and reset at the top of ``loadCtxList``.
        Without the flag the listener cannot disambiguate canonical vs
        runtime-only items after the list is rebuilt — the card's
        ``data-canonical-path`` attribute is gone with the wiped DOM.
        """
        text = ctx_gateway_js_text()
        # Declaration includes the field with a default.
        assert re.search(
            r"_ctxCurrentDetail\s*=\s*\{[^}]*runtimeOnly\s*:\s*false[^}]*\}",
            text,
        ), "_ctxCurrentDetail declaration must include runtimeOnly: false"
        # Canonical loader sets runtimeOnly: false.
        canonical_assigns = re.findall(
            r"_ctxCurrentDetail\s*=\s*\{\s*type\s*,\s*name\s*,\s*runtimeOnly\s*:\s*false\s*\}",
            text,
        )
        assert canonical_assigns, "loadCtxDetail must set _ctxCurrentDetail.runtimeOnly = false"
        # Runtime-only loader sets runtimeOnly: true.
        runtime_assigns = re.findall(
            r"_ctxCurrentDetail\s*=\s*\{\s*type\s*,\s*name\s*,\s*runtimeOnly\s*:\s*true\s*\}",
            text,
        )
        assert runtime_assigns, (
            "_ctxLoadRuntimeOnlyDetail must set _ctxCurrentDetail.runtimeOnly = true"
        )

    def test_q_pr2_nav_label_translated_in_ko(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Q-PR2 Drift-1 (updated for the U9 feature-naming pass): the
        Context Gateway sidebar used to name the same feature four ways.
        The feature name now lives on the sidebar *group* header
        (``settings.nav.integrations``, formerly "Agent Integrations"),
        matching the body H2 (``settings.ctx.overview_title``), while the
        first nav *item* (``settings.nav.ctx_overview``) is the generic
        "Overview"/"개요" entry under it. Pin the group↔H2 parity that
        the user sees, plus the original Drift-1 invariant that the KO
        sidebar labels are actually translated.

        Negative cross-locale assertion catches the silent ``ko = en``
        regression that ``test_ko_has_all_en_keys`` (key parity) cannot
        detect — that test only checks the *key* exists in ko, not that
        the *value* is translated."""
        assert ko["settings.nav.ctx_overview"] == "개요", (
            f"ko sidebar item label must be translated; got: {ko['settings.nav.ctx_overview']!r}"
        )
        assert ko["settings.nav.ctx_overview"] != en["settings.nav.ctx_overview"], (
            "ko settings.nav.ctx_overview must not silently equal the en "
            "value (Drift-1 regression — KO sidebar showing English literal)"
        )
        assert ko["settings.nav.integrations"] == "컨텍스트 게이트웨이", (
            f"ko sidebar group label must be translated; got: {ko['settings.nav.integrations']!r}"
        )
        for name, locale in (("en", en), ("ko", ko)):
            assert locale["settings.nav.integrations"] == locale["settings.ctx.overview_title"], (
                f"{name} sidebar group label and body H2 must match — the "
                "feature name parity is what the user actually sees when "
                "clicking into the Context Gateway group (U9)"
            )

    def test_q_pr2_overview_desc_is_tier_agnostic(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Q-PR2 Drift-3: the Context Gateway dashboard description must
        not enumerate individual tile names. The desc is rendered
        unconditionally via ``data-i18n="settings.ctx.overview_desc"``
        and the tile set evolves over time (Custom Commands graduated
        from dev to prod alongside Skills/Subagents/Hooks), so any
        enumeration in the desc is wrong as soon as a tile is added,
        removed, or renamed.

        Word-bounded, case-sensitive, each token checked separately so a
        creative future regression (``"Subagents and Skills"``,
        ``"Skills/Hooks"``, etc.) is caught with the same strictness as
        the original ``"Skills, Subagents, and Hooks"`` phrasing.

        KO uses substring (not word-bounded) because Korean has no word
        boundary character; ``"훅"`` matches inside ``"훅을"`` etc. — that's
        the desired strictness, since the desc is intentionally
        tile-agnostic and shouldn't mention the term at all in any
        inflection.

        Positive anchors keep ``"Claude Code"`` + ``"Codex"`` in both
        locales — those are the runtime-name examples that survive
        generalization and removing them would also be a copy-polish
        regression."""
        forbidden_en = {"Skills", "Subagents", "Hooks"}
        desc_en = en["settings.ctx.overview_desc"]
        present_en = {t for t in forbidden_en if re.search(rf"\b{t}\b", desc_en)}
        assert not present_en, (
            f"en overview_desc reintroduced tile-name enumeration: "
            f"{sorted(present_en)} (must stay tile-agnostic so the desc "
            f"doesn't lie when the tile set changes)"
        )

        forbidden_ko = {"스킬", "서브에이전트", "훅"}
        desc_ko = ko["settings.ctx.overview_desc"]
        present_ko = {t for t in forbidden_ko if t in desc_ko}
        assert not present_ko, (
            f"ko overview_desc reintroduced tile-name enumeration: "
            f"{sorted(present_ko)} (must stay tile-agnostic)"
        )

        for locale_name, desc in (("en", desc_en), ("ko", desc_ko)):
            assert "Claude Code" in desc, (
                f"{locale_name} overview_desc must still anchor 'Claude Code' "
                f"as a concrete runtime example"
            )
            assert "Codex" in desc, (
                f"{locale_name} overview_desc must still anchor 'Codex' "
                f"as a concrete runtime example"
            )

    def test_q_pr3_overview_desc_inline_fallback_matches_locale(self, en: dict[str, str]) -> None:
        """Q-PR3 Codex minor 1: the inline ``<p>`` text inside
        ``data-i18n="settings.ctx.overview_desc"`` is the **fallback**
        rendered when ``i18n.js`` hasn't yet replaced the node — most
        commonly during the first paint before ``/locales/{lang}.json``
        arrives, but also if the fetch fails. Q-PR2 generalized the
        locale value ("Sync memtomem agent runtime artifacts to Claude
        Code, Codex, and other detected runtimes.") but left the inline
        fallback at index.html:773 frozen on the pre-Q-PR2 enumerative
        copy ("Skills, Subagents, and Hooks…"). This pin keeps the
        fallback equal to the en locale value so a future locale-only
        edit can't silently drift the fallback again."""
        html = (_STATIC_JS_DIR / "index.html").read_text(encoding="utf-8")
        m = re.search(
            r'<p[^>]*data-i18n="settings\.ctx\.overview_desc"[^>]*>([^<]+)</p>',
            html,
        )
        assert m, (
            'Could not locate the data-i18n="settings.ctx.overview_desc" '
            "<p> in index.html — the markup shape changed and this pin "
            "needs to be updated."
        )
        inline_fallback = m.group(1)
        expected = en["settings.ctx.overview_desc"]
        assert inline_fallback == expected, (
            f"index.html inline fallback for settings.ctx.overview_desc "
            f"drifted from the en locale value.\n"
            f"  inline:   {inline_fallback!r}\n"
            f"  en value: {expected!r}"
        )
        # Symmetric negative: catch the pre-Q-PR2 enumerative copy
        # creeping back even if the en value is also reverted (single
        # point of failure for the equality check above).
        assert "Skills, Subagents" not in inline_fallback, (
            "index.html inline fallback reintroduced the pre-Q-PR2 tile "
            "enumeration; Drift-3 / Q-PR2 generalized this away — see "
            "test_q_pr2_overview_desc_is_tier_agnostic."
        )

    def test_q_pr3_settings_status_replace_is_global(self) -> None:
        """Q-PR3 Visual-4: the settings tile's badge-text fallthrough for
        unknown ``d.status`` values uses ``replace(/_/g, ' ')`` (global
        regex) so a future multi-underscore status — for example
        ``needs_user_confirm`` — renders as ``"needs user confirm"``.

        The pre-Q-PR3 form ``replace('_', ' ')`` only swapped the FIRST
        underscore, producing ``"needs user_confirm"``: a silent partial-
        translation that the existing ``_SETTINGS_STATUS_I18N`` map would
        need to grow alongside every new status to mask. The global form
        keeps the defensive fallback robust without coupling each new
        status string to a synchronous map update.

        Static-source pin: looks for the regex form on the settings
        branch and explicitly forbids the single-arg literal form.
        """
        text = ctx_gateway_js_text()
        # Positive — the global regex form is present on the settings
        # status fallthrough.
        assert re.search(
            r"\(d\.status\s*\|\|\s*''\)\.replace\(\/_\/g,\s*' '\)",
            text,
        ), (
            "Settings tile badge-text fallthrough must use "
            "replace(/_/g, ' ') so multi-underscore statuses render fully — "
            "see Visual-4 in the Q-PR3 plan."
        )
        # Symmetric negative — the single-replace literal form must not
        # appear on a status fallthrough. The pattern is narrow enough
        # to exclude unrelated single-replace calls.
        assert not re.search(
            r"\(d\.status\s*\|\|\s*''\)\.replace\('_',\s*' '\)",
            text,
        ), (
            "Found legacy replace('_', ' ') (single replace) on the "
            "settings status fallthrough — this drops every underscore "
            "after the first. Use replace(/_/g, ' ') instead (Visual-4)."
        )

    def test_q_pr3_settings_tile_count_not_glyph(self) -> None:
        """Q-PR3 Visual-1 (static pin for the part the Playwright spec
        also exercises dynamically): the big-number slot of the settings
        tile must render the generic ``${total}`` like the other three
        tiles, not the legacy ``typ.key === 'settings' ? glyph : total``
        ternary (``\\u2714`` for in_sync, ``\\u26A0`` otherwise).

        Catches a frontend-only revert that brings back the visual-weight
        asymmetry without needing the browser harness. The Playwright
        spec stubs the API and asserts the rendered text; this pin
        catches the source change at the layer above."""
        text = ctx_gateway_js_text()
        m = re.search(
            r'<div class="ctx-overview-count">\$\{([^}]+)\}</div>',
            text,
        )
        assert m, (
            "Could not locate the .ctx-overview-count template "
            "expression — the markup shape changed and this pin needs "
            "to be updated."
        )
        expr = m.group(1).strip()
        assert expr == "total", (
            f"ctx-overview-count must render ${{total}} for every tile "
            f"(Q-PR3 Visual-1: settings tile aligned with the other three). "
            f"Got: {expr!r}"
        )
        # Symmetric negative — the legacy glyph branch markers must not
        # appear in the rendering line.
        assert "✔" not in m.group(0), (
            "Found legacy '\\u2714' glyph on the count line — Visual-1 "
            "removed the per-tile glyph branch."
        )
        assert "⚠" not in m.group(0).lower(), (
            "Found legacy '\\u26A0' glyph on the count line — Visual-1 "
            "removed the per-tile glyph branch."
        )


# ── S2.4: Config panel localization ────────────────────────────────────────
#
# The Config tab moved its hard-coded English ``_CONFIG_LABELS`` /
# ``_CONFIG_GUIDES`` strings into the ``settings.config.*`` locale family so the
# panel renders Korean. Row labels and guide content (section titles, 1-line
# descriptions, per-field item label+text, how-to title/summary/warn) are keyed;
# the deep ``howto.steps`` and ``envs`` snippets stay English on purpose (command
# / ``MEMTOMEM_*`` reference) with a localized one-line summary above them. These
# guards keep the JS render path and the locale files in sync.

_SETTINGS_CONFIG_JS = _STATIC_JS_DIR / "settings-config.js"


def _balanced_object(src: str, start_marker: str) -> str:
    """Return the brace-balanced ``{...}`` literal that follows ``start_marker``."""
    i = src.index(start_marker)
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[j : k + 1]
    raise AssertionError(f"unbalanced braces after {start_marker!r}")


def _config_label_fields() -> dict[str, list[str]]:
    """Parse ``_CONFIG_LABEL_FIELDS`` (section -> [field, ...]) from the JS."""
    block = _balanced_object(
        _SETTINGS_CONFIG_JS.read_text(encoding="utf-8"), "const _CONFIG_LABEL_FIELDS"
    )
    out: dict[str, list[str]] = {}
    for m in re.finditer(r"(\w+):\s*\[(.*?)\]", block, re.DOTALL):
        out[m.group(1)] = re.findall(r"'([^']+)'", m.group(2))
    return out


def _config_guide_sections() -> dict[str, dict]:
    """Parse ``_CONFIG_GUIDES`` -> {section: {items, warn, envs}} from JS.

    Each section literal opens with its ``items:`` array (id slugs, not prose);
    ``warn: true`` marks the sections whose how-to carries a localized warning;
    ``envs`` is the copyable env-var block, kept verbatim including blank lines.
    """
    block = _balanced_object(
        _SETTINGS_CONFIG_JS.read_text(encoding="utf-8"), "const _CONFIG_GUIDES"
    )
    heads = [(m.group(1), m.start()) for m in re.finditer(r"\n  (\w+):\s*\{", block)]
    heads.append(("__end__", len(block)))
    out: dict[str, dict] = {}
    for (name, pos), (_, nxt) in zip(heads, heads[1:]):
        seg = block[pos:nxt]
        im = re.search(r"items:\s*\[(.*?)\]", seg, re.DOTALL)
        em = re.search(r"envs:\s*\[(.*?)\]", seg, re.DOTALL)
        out[name] = {
            "items": re.findall(r"'([^']+)'", im.group(1)) if im else [],
            "warn": "warn: true" in seg,
            "envs": re.findall(r"'([^']*)'", em.group(1)) if em else [],
        }
    return out


# Knobs each embedding provider actually reads (embedding/onnx.py, ollama.py,
# openai.py). A copied example must not carry a knob its provider ignores.
_ONNX_ONLY_KNOBS = ("ONNX_BATCH_SIZE", "MAX_SEQUENCE_TOKENS", "ONNX_CPU_MEM_ARENA", "THREADS")
_NOT_ONNX_KNOBS = ("BASE_URL", "API_KEY", "BATCH_SIZE")


class TestEmbeddingGuideEnvExample:
    """#2466 — the Settings > Embedding env example is one block per provider."""

    @staticmethod
    def _groups() -> dict[str, list[str]]:
        envs = _config_guide_sections()["embedding"]["envs"]
        assert envs, "could not parse the embedding guide's envs block"
        groups: dict[str, list[str]] = {}
        current: list[str] | None = None
        for line in envs:
            if line.startswith("#"):
                current = []
                continue
            if not line:
                continue
            assert current is not None, f"env line before any provider heading: {line!r}"
            current.append(line)
            if line.startswith("MEMTOMEM_EMBEDDING__PROVIDER="):
                provider = line.split("=", 1)[1]
                assert provider not in groups, f"two blocks select provider {provider!r}"
                groups[provider] = current
        return groups

    @staticmethod
    def _knobs(lines: list[str]) -> set[str]:
        return {line.split("=", 1)[0].removeprefix("MEMTOMEM_EMBEDDING__") for line in lines}

    def test_each_block_selects_exactly_one_provider(self) -> None:
        groups = self._groups()
        assert set(groups) == {"onnx", "ollama"}, sorted(groups)
        for provider, lines in groups.items():
            selects = [ln for ln in lines if ln.startswith("MEMTOMEM_EMBEDDING__PROVIDER=")]
            assert len(selects) == 1, (provider, selects)

    def test_onnx_block_carries_only_knobs_onnx_reads(self) -> None:
        knobs = self._knobs(self._groups()["onnx"])
        assert set(_ONNX_ONLY_KNOBS) <= knobs, knobs
        assert not knobs & set(_NOT_ONNX_KNOBS), knobs & set(_NOT_ONNX_KNOBS)

    def test_onnx_block_leaves_the_dimension_to_the_model(self) -> None:
        # ONNX does read DIMENSION, but E5-small sets 384 itself and any other
        # value is refused, so a copyable example is safer without it (#2462).
        assert "DIMENSION" not in self._knobs(self._groups()["onnx"])

    def test_ollama_block_carries_no_onnx_or_openai_knob(self) -> None:
        knobs = self._knobs(self._groups()["ollama"])
        assert not knobs & set(_ONNX_ONLY_KNOBS), knobs & set(_ONNX_ONLY_KNOBS)
        # Ollama builds an unauthenticated client; only the OpenAI provider reads it.
        assert "API_KEY" not in knobs, knobs


class TestConfigPanelI18n:
    """S2.4 — the Config tab must render through ``settings.config.*`` keys."""

    def test_config_label_and_item_keys_present(
        self, en: dict[str, str], ko: dict[str, str]
    ) -> None:
        """Every field label and guide item the JS will request must exist in
        BOTH locales. Keys are derived straight from ``_CONFIG_LABEL_FIELDS`` and
        ``_CONFIG_GUIDES`` so adding a field/item without its translation fails
        here (no hand-maintained duplicate list to drift)."""
        required: set[str] = set()
        label_fields = _config_label_fields()
        assert label_fields, "Could not parse _CONFIG_LABEL_FIELDS from settings-config.js"
        for section, fields in label_fields.items():
            for field in fields:
                required.add(f"settings.config.label.{section}.{field}")
        guides = _config_guide_sections()
        assert guides, "Could not parse _CONFIG_GUIDES from settings-config.js"
        for section, info in guides.items():
            required.add(f"settings.config.guide.{section}.title")
            required.add(f"settings.config.guide.{section}.desc")
            required.add(f"settings.config.guide.{section}.howto.title")
            required.add(f"settings.config.guide.{section}.howto.summary")
            if info["warn"]:
                required.add(f"settings.config.guide.{section}.howto.warn")
            for item in info["items"]:
                required.add(f"settings.config.guide.{section}.item.{item}.label")
                required.add(f"settings.config.guide.{section}.item.{item}.text")
        missing_en = sorted(required - set(en))
        missing_ko = sorted(required - set(ko))
        assert not missing_en, f"Config keys missing from en.json: {missing_en}"
        assert not missing_ko, f"Config keys missing from ko.json: {missing_ko}"

    def test_config_static_keys_present(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Section headers + the non-derived Config UI strings (badges, banners,
        re-index actions, RRF balance display, select hints) must be keyed, with
        ``{error}`` / ``{bm25}`` / ``{dense}`` placeholders preserved in both
        locales."""
        required: dict[str, set[str]] = {
            "settings.config.section.embedding": set(),
            "settings.config.section.storage": set(),
            "settings.config.section.search": set(),
            "settings.config.section.decay": set(),
            "settings.config.section.mmr": set(),
            "settings.config.section.rerank": set(),
            "settings.config.section.indexing": set(),
            "settings.config.section.namespace": set(),
            "settings.config.readonly_badge": set(),
            "settings.config.no_guide": set(),
            "settings.config.load_failed": {"error"},
            "settings.config.badge_restart": set(),
            "settings.config.badge_live": set(),
            "settings.config.env_vars_title": set(),
            "settings.config.reload_invalid": {"error"},
            "settings.config.reload_external": set(),
            "settings.config.reindex_both": set(),
            "settings.config.reindex_fts": set(),
            "settings.config.reindex_chunk": set(),
            "settings.config.reindex_fts_btn": set(),
            "settings.config.reindex_all_btn": set(),
            "settings.config.rrf_balanced": set(),
            "settings.config.rrf_bm25_only": set(),
            "settings.config.rrf_dense_only": set(),
            "settings.config.rrf_mix": {"bm25", "dense"},
            "settings.config.select.tokenizer.unicode61": set(),
            "settings.config.select.tokenizer.kiwipiepy": set(),
            "settings.config.select.structured_mode.original": set(),
            "settings.config.select.structured_mode.recursive": set(),
            "settings.config.decay_status_active": {"days"},
            "settings.config.decay_status_inactive": set(),
            "settings.config.ns_default": {"ns"},
            "settings.config.ns_auto_active": set(),
            "common.dismiss": set(),
        }
        missing_en = set(required) - set(en)
        missing_ko = set(required) - set(ko)
        assert not missing_en, f"Config keys missing from en.json: {sorted(missing_en)}"
        assert not missing_ko, f"Config keys missing from ko.json: {sorted(missing_ko)}"
        bad_ph: list[str] = []
        for key, params in required.items():
            for name, locale in [("en", en), ("ko", ko)]:
                got = set(_PLACEHOLDER_RE.findall(locale[key]))
                if got != params:
                    bad_ph.append(f"  {name} {key}: expected {params}, got {got}")
        assert not bad_ph, "Config placeholder drift:\n" + "\n".join(bad_ph)

    def test_no_hardcoded_config_labels(self) -> None:
        """``settings-config.js`` must not carry hard-coded English row labels or
        guide prose (the pre-S2.4 pattern). ``_CONFIG_LABEL_FIELDS`` holds only
        identifier slugs and ``_CONFIG_GUIDES`` holds no ``title``/``desc``/
        ``label``/``text`` prose keys — those render through ``t()``. The English
        ``howto.steps`` / ``envs`` snippets are the intended exception and are not
        scanned here."""
        text = _SETTINGS_CONFIG_JS.read_text(encoding="utf-8")

        # The English {field: label} map and inline _SECTION_TITLES map are gone.
        assert "const _CONFIG_LABELS " not in text, (
            "Re-introduced the English _CONFIG_LABELS map — labels must render via "
            "t('settings.config.label.<section>.<field>')."
        )
        assert "_SECTION_TITLES" not in text, (
            "Re-introduced the inline English _SECTION_TITLES map — section headers "
            "must render via t('settings.config.section.<section>')."
        )

        # _CONFIG_LABEL_FIELDS values are identifier slugs, never English prose.
        for section, fields in _config_label_fields().items():
            for field in fields:
                assert re.fullmatch(r"[a-z0-9_]+", field), (
                    f"_CONFIG_LABEL_FIELDS[{section!r}] has a non-identifier entry "
                    f"{field!r} — it must be a config field name, not a label."
                )

        # The migrated prose fields no longer live in the _CONFIG_GUIDES literal.
        # Word-boundary match so a future key like ``subtitle:`` can't slip past a
        # bare ``in`` substring check, and so the legitimate ``items:`` / ``envs:``
        # / ``howto:`` / ``restart:`` / ``warn:`` / ``steps:`` keys never match.
        guides_block = _balanced_object(text, "const _CONFIG_GUIDES")
        prose_field = re.search(r"\b(title|desc|label|text):", guides_block)
        assert prose_field is None, (
            f"Found a {prose_field.group(1)!r} prose field in _CONFIG_GUIDES — that "
            "content moved to settings.config.guide.* locale keys; only items/envs/"
            "howto remain."
        )

        # The render path resolves the localized families.
        for needle in (
            "settings.config.label.",
            "settings.config.section.",
            "`settings.config.guide.${section}`",
        ):
            assert needle in text, (
                f"Config render path no longer references {needle!r} — the panel "
                "may have stopped localizing."
            )


class TestSearchSurfaceJargonFree:
    """S3.3 — the default search surface must stay free of retrieval-engine
    jargon. Stage 1 removed BM25/Dense/RRF/Top-K from ``search.help`` and hid
    the retrieval funnel behind the "Advanced details" disclosure; Stage 3 adds
    a regression backstop so the acronyms can't creep back into the first-time
    user's view. The terms are *defined* once in the ``glossary.*`` keys (and in
    the Config panel's own guides), so those namespaces are out of scope here —
    this guard only watches the ``search.*`` copy and the help-tip prose that
    renders inside the results panel.
    """

    # Retrieval internals a first-time user should never meet on the default
    # search surface. ``re.ASCII`` makes ``\b`` use ASCII word chars only — so a
    # Latin acronym glued to a Korean particle ("BM25는", "Dense는", "RRF가")
    # still sits at an ASCII word boundary and trips the guard (a Unicode ``\b``
    # treats "25" and "는" as both-word, leaving no boundary, and misses it).
    # Case-folded, so "BM25", "Bm25", "top-k", "top k", "TopK" all match.
    # ``dense`` stays ASCII-bounded so "condensed" / the "bm25_candidates"
    # identifier are excluded; ``rerank`` is intentionally NOT here — "Reranking
    # on" is the accepted plain-language status label (``search.status_rerank_on``).
    _JARGON_RE = re.compile(
        r"\b(bm25|rrf|top[- ]?k|mmr|dense|reciprocal rank)\b", re.IGNORECASE | re.ASCII
    )

    def test_search_surface_jargon_free(self, en: dict[str, str], ko: dict[str, str]) -> None:
        """Every ``search.*`` value (both locales) must be jargon-free. The
        acronyms live single-source in ``glossary.*`` and the Config guides; the
        search microcopy abstracts them ("Hybrid search", "Relevance",
        "Reranking on"). A new search string carrying BM25/RRF/Top-K/MMR/Dense
        fails here — surface the friendly term and let the glossary define the
        acronym."""
        leaks: list[str] = []
        for name, locale in [("en", en), ("ko", ko)]:
            for key, value in locale.items():
                if not key.startswith("search.") or not isinstance(value, str):
                    continue
                m = self._JARGON_RE.search(value)
                if m:
                    leaks.append(f"  {name} {key}: raw {m.group(0)!r} — {value!r}")
        assert not leaks, (
            "S3.3: search.* copy must stay free of retrieval-engine jargon "
            "(BM25/RRF/Top-K/MMR/Dense). Use the friendly term in the search "
            "surface and define the acronym in a glossary.* key instead:\n" + "\n".join(leaks)
        )

    def test_search_js_no_jargon_literals(self) -> None:
        """The results-panel help-tip prose must be sourced from
        ``t('glossary.search_pipeline')``, not a hardcoded ``data-help`` literal,
        so the BM25/Dense/RRF explanation localizes and lives single-source in
        the glossary. Scan ``app.js`` + ``settings-config.js`` for *static*
        ``data-help="..."`` attribute values carrying retrieval jargon.

        A templated value (``data-help="${...}"``) is the desired shape — it
        resolves through ``t()`` at render time — and is skipped (it contains a
        ``${``). The funnel's bare stage labels (``<span ...>BM25</span>``) and
        the pipeline-config status badges (``label: 'BM25 Off'``) are NOT
        help-tip prose and stay out of scope: they render only inside the
        "Advanced details" reveal / for non-default settings, never on the
        first-time default surface."""
        leaks: list[str] = []
        attr_re = re.compile(r'data-help="([^"]*)"')
        for name in ("app.js", "settings-config.js"):
            text = (_STATIC_JS_DIR / name).read_text(encoding="utf-8")
            for m in attr_re.finditer(text):
                value = m.group(1)
                if "${" in value:  # templated → localizes through t(), good
                    continue
                jm = self._JARGON_RE.search(value)
                if jm:
                    lineno = text.count("\n", 0, m.start()) + 1
                    leaks.append(f"  {name}:{lineno}: data-help {jm.group(0)!r} — {value!r}")
        assert not leaks, (
            "S3.3: a results help-tip still hardcodes retrieval jargon in a "
            "data-help literal — source it from t('glossary.search_pipeline') so "
            "it localizes and the jargon lives single-source in the glossary:\n" + "\n".join(leaks)
        )

        # Positive contract: the funnel help-tip must resolve the glossary key.
        # The ``${`` skip above trusts any templated value, so a regression to a
        # hardcoded *templated* fallback (``data-help="${pipelineFallback}"``)
        # would slip past it — this assertion catches that by pinning that the
        # render path actually calls ``t('glossary.search_pipeline')``.
        app_text = (_STATIC_JS_DIR / "app.js").read_text(encoding="utf-8")
        assert "t('glossary.search_pipeline')" in app_text, (
            "app.js no longer resolves t('glossary.search_pipeline') for the "
            "retrieval funnel help-tip — its prose must come from the glossary so "
            "it localizes (data-help=\"${escapeHtml(t('glossary.search_pipeline'))}\")."
        )

    def test_jargon_regex_catches_latin_with_korean_particles(self) -> None:
        """Pin the boundary behavior the ``re.ASCII`` flag buys us: Latin jargon
        glued to a Korean particle (the realistic ko.json leak "BM25는 키워드…")
        and the spaced "Top K" form must match, while words that merely contain a
        token ("condensed", the "bm25_candidates" identifier) and the accepted
        "Reranking" status must not."""
        must_match = [
            "BM25는 키워드 일치",
            "Dense는 의미",
            "RRF가 합칩니다",
            "Top K 결과",
            "top-k",
            "topk",
        ]
        must_not = [
            "condensed milk",
            "bm25_candidates",
            "Reranking on",
            "재정렬 켜짐",
            "rank order",
        ]
        missed = [s for s in must_match if not self._JARGON_RE.search(s)]
        false_pos = [s for s in must_not if self._JARGON_RE.search(s)]
        assert not missed, f"_JARGON_RE failed to catch jargon: {missed}"
        assert not false_pos, f"_JARGON_RE false-positived on benign text: {false_pos}"
