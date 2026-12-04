"""Privacy module — pattern surface, scan window, counter behavior.

These tests pin the parent-side trust boundary at the unit level. The
wire-in tests for ``mem_add`` / ``mem_batch_add`` live in
``test_memory_crud_redaction.py``.

Drift-prevention notes embedded as test pins:

- ``test_pattern_count_pinned`` — the parent set is the STM-synced
  secrets-only subset (email/PII excluded by design) plus the LTM-origin
  secret-class additions of #1488; the exact count is pinned so a silent
  add/drop fails loudly.
- ``test_fixtures_cover_every_pattern`` — every DEFAULT_PATTERNS entry has
  a paired positive/negative JS-translation fixture, so a new pattern
  cannot be added without a parity fixture.
- ``test_clean_inputs_have_no_hit`` — direct contract pin: well-formed
  contact-note prose (emails, phone numbers, plain text) must pass
  through untouched. Future drift toward PII inclusion would break this
  immediately.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re

import pytest

from memtomem import privacy


@pytest.fixture(autouse=True)
def _reset_counters():
    privacy.reset_for_tests()
    yield
    privacy.reset_for_tests()


# Golden SHA-256 over the newline-joined ``DEFAULT_PATTERNS`` strings.
# ``test_pattern_count_pinned`` catches a silent add/drop; this catches a
# silent EDIT of a pattern body. The set is mirrored byte-identical and
# same-order with memtomem-stm's ``CREDENTIAL_PATTERNS`` (see the privacy.py
# module docstring), and the STM suite pins the SAME constant (same variable
# name, greppable across both repos), so tightening one side alone fails
# that side's suite — updating a pattern is a deliberate two-sided bump.
# A cross-import equality test is off the table by design: STM holds no
# Python-level dependency on memtomem core (memtomem-stm#559). During a
# deliberate divergence window (one side merged ahead of its sync — e.g. an
# LTM-origin addition awaiting its reverse mirror), bump the leading side's
# constant with a sync-tracking note, then re-align the trailing side's
# constant when the sync lands.
# LTM ahead of STM: the six GHSA-h6g8-pjgf-2j99 rules at the tail await their
# reverse mirror into memtomem-stm, whose suite still pins f6f3d9c3… for the
# first 20.
_SECRET_CLASS_SET_SHA256 = "f79e0a897c1355f19b1eeb5076411befa7ee614f5815874d369feba02c8ca7b1"


class TestPatternSurface:
    def test_pattern_count_pinned(self):
        # 13 STM-synced secret-class patterns (incl. the memtomem-stm#553
        # AWS-label, #562 quoted-label, #561 x-amz-security-token and
        # GHSA-mf67-ghgq-cv54 PKCS#8 forward-syncs) + 7 LTM-origin additions
        # (#1488) + 6 LTM-origin additions (GHSA-h6g8-pjgf-2j99). Bump
        # deliberately when adding a pattern so a silent add/drop surfaces here.
        assert len(privacy.DEFAULT_PATTERNS) == 26

    def test_pattern_content_pinned_for_stm_sync(self):
        joined = "\n".join(privacy.DEFAULT_PATTERNS).encode("utf-8")
        assert hashlib.sha256(joined).hexdigest() == _SECRET_CLASS_SET_SHA256, (
            "DEFAULT_PATTERNS content changed — this set mirrors memtomem-stm's "
            "CREDENTIAL_PATTERNS in the same order; bump _SECRET_CLASS_SET_SHA256 "
            "and mirror the change into STM with its pin of the same name "
            "(memtomem-stm#559). While one side is ahead, the note above the "
            "constant says which strings differ"
        )

    @pytest.mark.parametrize(
        "clean_input",
        [
            "user@example.com",
            "Email me at jane.doe+work@acme.io about the meeting.",
            "Call 555-123-4567 for the on-call rotation.",
            "Met with John today to discuss Q2 plans.",
            "The IPv4 address 192.168.1.1 is the gateway.",
            "Note: discussed deploys with team@acme.io and shipping@vendor.co",
        ],
    )
    def test_clean_inputs_have_no_hit(self, clean_input):
        hits = privacy.scan(clean_input)
        assert hits == [], f"Expected zero hits for clean input {clean_input!r}; got {hits!r}"


class TestScan:
    @pytest.mark.parametrize(
        "secret_sample",
        [
            "api_key: AKIAIOSFODNN7EXAMPL",
            "password = hunter2hunter2",
            # Quoted-JSON label (memtomem-stm#562 forward-sync) — the closing
            # quote blocks the unquoted rules' [:=].
            '"password": "hunter2"',
            # AWS wire label (memtomem-stm#561 forward-sync) — header line as
            # botocore DEBUG logs emit it (value is FAKE).
            "x-amz-security-token: FAKEFwoGZXIvYXdzFAKE",
            "sk-" + "a" * 30,
            "github_pat_" + "x" * 30,
            "sk_live_" + "a" * 25,
            "npm_" + "a" * 30,
            "AKIAIOSFODNN7EXAMPLE",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIicm9vdA.SflKxwRJSMeK",
            "-----BEGIN RSA PRIVATE KEY-----",
            # PKCS#8, plain and encrypted (memtomem-stm GHSA-mf67-ghgq-cv54).
            "-----BEGIN PRIVATE KEY-----",
            "-----BEGIN ENCRYPTED PRIVATE KEY-----",
            # --- #1488 LTM-origin additions (all examples are FAKE) -----
            # Modern OpenAI key: legacy ``sk-`` rule misses these (hyphen
            # after "proj" halts the run) — must hit via the T3BlbkFJ rule.
            "sk-proj-FAKE0aaaa1111bbbb2222cccc3333T3Blbk" + "FJEXAMPLE0dddd4444eeee5555ffff6666",
            # Anthropic key (FAKE) — exact 93-char body + AA terminal.
            "sk-ant-api03-" + ("FAKEfake0123456789" * 6)[:93] + "AA",
            # GitHub server-to-server token (gh*_ family, FAKE).
            "ghs_FAKEfake0123456789FAKEfake0123456789",
            # Google API key, AIza + 35 (FAKE).
            "AIzaSy0_-BcdSy0_-BcdSy0_-BcdSy0_-BcdSy0",
            # GitLab PAT (FAKE) — exact 20-char body.
            "glpat-" + ("FAKEfake0123456789" * 2)[:20],
            # Hugging Face token, hf_ + 34 (FAKE).
            "hf" + "_FAKEfake0123456789FAKEfake01234567",
            # PyPI upload token, macaroon header (FAKE).
            "pypi-AgEIcHlwaS5vcmcFAKEfake0123456789FAKEfake0123456789FAKEfake0123456789",
        ],
    )
    def test_each_secret_pattern_hits(self, secret_sample):
        hits = privacy.scan(secret_sample)
        assert hits, f"Expected at least one hit for sample {secret_sample!r}"

    def test_clean_text_returns_empty_list(self):
        assert privacy.scan("Just a regular note about coffee.") == []

    def test_secret_within_first_10k_is_seen(self):
        # Baseline: a secret near the old 10 K boundary still hits. Pin
        # both edges of the former cap so a future re-introduction of a
        # truncation can't hide a regression behind "the test only used
        # short inputs."
        within = "a" * 9_900 + "sk-" + "a" * 30
        assert privacy.scan(within)

    def test_secret_past_former_10k_window_is_seen(self):
        # Pin-and-invert (memory: pin_invert_symmetric_assertion): the
        # earlier revision truncated at 10K chars and asserted ``== []``
        # for a secret past that mark. ``scan()`` now covers the entire
        # input, so the same shape must hit. A regression that re-adds
        # the cap fails this assertion loudly.
        #
        # Uses the ``sk-`` prefix shape (the sk-/ghp_/xox rule)
        # rather than the AWS AKIA shape — the latter is anchored with
        # ``\b`` and would silently no-match against a leading run of
        # word chars even when the scan does cover the position, which
        # would conflate two distinct regression modes.
        past = "a" * 10_001 + "sk-" + "a" * 30
        assert privacy.scan(past), (
            "scan() must cover the entire input — secrets past the former "
            "10K window must not silently bypass the trust boundary"
        )

    def test_explicit_empty_pattern_set_returns_no_hit(self):
        assert privacy.scan("AKIAIOSFODNN7EXAMPLE", patterns=()) == []


class TestEnforceWriteGuard:
    """Helper unit tests. The wire-in tests for individual surfaces
    (``mem_add`` / ``mem_edit`` / Web routes / CLI / LangGraph) live in
    ``test_memory_crud_redaction.py`` and ``test_redaction_write_surfaces.py``.
    The unit-level pin here measures the helper's contract directly so a
    surface-level regression cannot mask a helper-level bug.
    """

    def test_clean_content_records_pass_and_returns_empty_hits(self):
        before = privacy.snapshot()["outcomes"]["pass"]
        result = privacy.enforce_write_guard(
            "Just a normal note about Q2 plans.", surface="unit_pass"
        )
        after = privacy.snapshot()["outcomes"]["pass"]

        assert result.decision == "pass"
        assert result.hits == []
        assert after == before + 1

    def test_secret_without_force_unsafe_records_blocked(self):
        before = privacy.snapshot()["outcomes"]["blocked"]
        result = privacy.enforce_write_guard("secret = sk-" + "a" * 30, surface="unit_block")
        after = privacy.snapshot()["outcomes"]["blocked"]

        assert result.decision == "blocked"
        assert result.hits, "blocked decision must surface hit count to caller"
        assert after == before + 1

    def test_secret_with_force_unsafe_records_bypassed_and_audit_logs(self, caplog):
        before = privacy.snapshot()["outcomes"]["bypassed"]
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            result = privacy.enforce_write_guard(
                "secret = sk-" + "a" * 30,
                surface="unit_bypass",
                force_unsafe=True,
                audit_context={"namespace": "default", "file": "notes.md"},
            )
        after = privacy.snapshot()["outcomes"]["bypassed"]

        assert result.decision == "bypassed"
        assert result.hits
        assert after == before + 1
        assert "redaction bypass" in caplog.text
        assert "surface=unit_bypass" in caplog.text
        # audit_context fields appear in the log line so operators can
        # correlate, but the secret bytes themselves never do.
        assert "namespace='default'" in caplog.text
        assert "file='notes.md'" in caplog.text
        assert "sk-" not in caplog.text, "Matched bytes must never reach the audit log"

    def test_clean_content_with_force_unsafe_records_pass_not_bypassed(self):
        """``bypassed`` only fires on a real hit. A clean write with the
        flag set is no different from a clean write without it — pin so
        the bypass label keeps measuring real escape-hatch usage rather
        than degrading into "kwarg was passed."
        """
        before = privacy.snapshot()["outcomes"]
        result = privacy.enforce_write_guard(
            "Plain prose, nothing sensitive.",
            surface="unit_clean_force",
            force_unsafe=True,
        )
        after = privacy.snapshot()["outcomes"]

        assert result.decision == "pass"
        assert after["pass"] == before["pass"] + 1
        assert after["bypassed"] == before["bypassed"]

    def test_secret_in_audit_context_value_is_redacted(self, caplog):
        """User-controllable audit-context fields (file path, upload
        filename, scratch key) can themselves embed the same secret
        that's being bypassed. The helper must scrub those values
        before they reach the audit log — otherwise the "matched bytes
        never reach logs" goal is undermined exactly when a bypass
        gets recorded.
        """
        secret = "sk-" + "a" * 30
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.enforce_write_guard(
                f"the body contains {secret}",
                surface="unit_ctx_redact",
                force_unsafe=True,
                audit_context={
                    "file": f"/tmp/notes-{secret}.md",
                    "namespace": "default",
                    "filename": f"{secret}.md",
                    "item_idx": 3,
                },
            )
        line = next(
            (r.getMessage() for r in caplog.records if "redaction bypass" in r.getMessage()),
            "",
        )
        assert secret not in line, f"Audit log leaked the matched bytes: {line!r}"
        # The redaction marker takes the value's place so operators see
        # the field was scrubbed rather than missing.
        assert "<redacted: secret-shape>" in line
        # Non-secret context fields and non-string values pass through.
        assert "namespace='default'" in line
        assert "item_idx=3" in line

    def test_long_audit_context_string_is_truncated(self, caplog):
        long_clean = "x" * 5000
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.enforce_write_guard(
                "secret = sk-" + "a" * 30,
                surface="unit_ctx_truncate",
                force_unsafe=True,
                audit_context={"path": long_clean},
            )
        line = next(
            (r.getMessage() for r in caplog.records if "redaction bypass" in r.getMessage()),
            "",
        )
        assert "...(truncated)" in line
        # Truncation cap keeps the line compact even with abusive context.
        assert len(line) < 1000

    def test_audit_log_without_context_still_records_shape_metadata(self, caplog):
        """An ``audit_context=None`` bypass still emits the structured
        ``surface=…, content_chars=…, hits=…`` triple. The
        ``audit_context`` block is optional sugar for downstream
        forensics; the core shape is always present.
        """
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.enforce_write_guard(
                "secret = sk-" + "a" * 30,
                surface="unit_no_ctx",
                force_unsafe=True,
            )
        line = next(
            (r.getMessage() for r in caplog.records if "redaction bypass" in r.getMessage()),
            "",
        )
        assert "surface=unit_no_ctx" in line
        assert "content_chars=" in line
        assert "hits=" in line
        # No double-comma artefact from an empty context block.
        assert ", , " not in line
        # Matched bytes never leak into the log line.
        assert "sk-" not in line


class TestCounter:
    def test_record_increments_outcome_and_by_tool(self):
        privacy.record("blocked", "mem_add")
        privacy.record("blocked", "mem_add")
        privacy.record("pass", "mem_add")
        privacy.record("bypassed", "mem_batch_add")

        snap = privacy.snapshot()
        # ``blocked_project_shared`` (ADR-0011) is exposed as 0 here —
        # the outcome dict is keyed off ``_VALID_OUTCOMES`` and every
        # known label appears, even unused ones, so dashboards show a
        # stable schema.
        assert snap["outcomes"] == {
            "blocked": 2,
            "pass": 1,
            "bypassed": 1,
            "blocked_project_shared": 0,
            "exempted": 0,
        }
        assert snap["by_tool"]["mem_add"] == {
            "blocked": 2,
            "pass": 1,
            "bypassed": 0,
            "blocked_project_shared": 0,
            "exempted": 0,
        }
        assert snap["by_tool"]["mem_batch_add"] == {
            "blocked": 0,
            "pass": 0,
            "bypassed": 1,
            "blocked_project_shared": 0,
            "exempted": 0,
        }

    def test_record_unknown_outcome_is_dropped(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.record("invalid_outcome", "mem_add")
        snap = privacy.snapshot()
        assert all(v == 0 for v in snap["outcomes"].values())
        assert "unknown outcome" in caplog.text

    def test_snapshot_is_deep_copy_safe(self):
        privacy.record("pass", "mem_add")
        snap = privacy.snapshot()
        snap["outcomes"]["pass"] = 999
        snap["by_tool"]["mem_add"]["pass"] = 999
        live = privacy.snapshot()
        assert live["outcomes"]["pass"] == 1
        assert live["by_tool"]["mem_add"]["pass"] == 1

    def test_reset_for_tests_clears_state(self):
        privacy.record("blocked", "mem_add")
        privacy.reset_for_tests()
        snap = privacy.snapshot()
        assert snap["outcomes"] == {
            "blocked": 0,
            "pass": 0,
            "bypassed": 0,
            "blocked_project_shared": 0,
            "exempted": 0,
        }
        assert snap["by_tool"] == {}


# ---------------------------------------------------------------------------
# JS-RegExp translator
#
# Background: the Web UI's compose-mode privacy warning needs to scan
# textarea content client-side using the same patterns the server
# enforces (#580). Python ``re`` and JS ``RegExp`` diverge on inline
# flag groups — ``new RegExp("(?i)foo")`` raises in JS — so the server
# translates patterns before serving them. These tests pin the
# translator's parity contract (Python re of translated body+flags must
# match the same fixtures as the original pattern) and lock the
# hard-reject set so future Python-only constructs can't slip through
# silently.
#
# Fixture-domain assumption: all positive/negative fixtures here are
# pure-ASCII. No rule uses ``\b``, which Python and JS read differently
# next to non-ASCII text (#3298; ``test_privacy_ascii_boundary.py`` covers
# those neighbours). ``\s`` and ``(?i)`` still differ between the two
# engines outside ASCII, which a direct re vs JS comparison would need a
# JS engine to see.
# ---------------------------------------------------------------------------


# Per-pattern positive + negative fixtures, paired by index with
# DEFAULT_PATTERNS. The positives are deliberately drawn from realistic
# secret shapes; the negatives are similar-looking strings that should
# NOT match (drift guard against a future translation accidentally
# broadening the pattern).
_PATTERN_FIXTURES: tuple[tuple[str, str], ...] = (
    # 0: api_key/secret_key/access_token (case-insensitive)
    ("API_KEY: abc123", "api keys are documented separately"),
    # 1: password/passwd/pwd
    ("Password = hunter2", "passport renewal next month"),
    # 2: general quoted-JSON label (memtomem-stm#562 forward-sync).
    #    Negative: the pwd exclusion — a working-directory field must not
    #    classify as credential-bearing.
    ('"password": "hunter2"', '"pwd": "/home/user"'),
    # 3: AWS secret-material label (memtomem-stm#553 forward-sync).
    #    Negative: an identifier that embeds the label — the unquoted
    #    branch's left boundary must reject it.
    ('"SessionToken": "FAKEFwoGZXIvYXdzFAKE"', "supports_session_token: true"),
    # 4: x-amz-security-token wire label (memtomem-stm#561 forward-sync).
    #    Negative: a kebab compound that embeds the label — the
    #    separator-only left boundary must reject it.
    ("x-amz-security-token: FAKEFwoGZXIvYXdzFAKE", "forward-x-amz-security-token: true"),
    # 5: sk-/ghp_/xox prefix
    ("token=sk-" + "a" * 30, "Sky color today is blue"),
    # 6: github_pat_
    ("github_pat_" + "x" * 30, "github_user joined the org"),
    # 7: stripe-style sk_live_, pk_test_, whsec_
    ("sk_live_" + "a" * 25, "sk_live_short"),
    # 8: npm_
    ("npm_" + "a" * 30, "npm install foo"),
    # 9: AWS access key id (AKIA/ASIA)
    ("AKIAIOSFODNN7EXAMPLE", "AKIA-no-good"),
    # 10: JWT
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIicm9vdA.SflKxwRJSMeK", "eyJ-not-a-jwt"),
    # 11: PEM private key header
    ("-----BEGIN RSA PRIVATE KEY-----", "RSA public key"),
    # 12: PKCS#8 private key header (memtomem-stm GHSA-mf67-ghgq-cv54
    #     forward-sync). Negative: the public-key header of the same shape.
    ("-----BEGIN ENCRYPTED PRIVATE KEY-----", "-----BEGIN PUBLIC KEY-----"),
    # 13: OpenAI modern (sk-proj-/svcacct-/admin-, T3BlbkFJ-anchored).
    #     Negative: a kebab slug with the prefix but no marker.
    (
        "sk-proj-FAKE0aaaa1111bbbb2222cccc3333T3Blbk" + "FJEXAMPLE0dddd4444eeee5555ffff6666",
        "sk-project-management-tool",
    ),
    # 14: Anthropic (sk-ant-NN-, exact 93-char body + AA). Negative: a
    #     digit-bearing kebab slug carrying the infix (a loose body matched
    #     it; the exact length + AA terminal rejects it).
    (
        "sk-ant-api03-" + ("FAKEfake0123456789" * 6)[:93] + "AA",
        "sk-ant-api03-release-notes-2026-migration-guide",
    ),
    # 15: GitHub gh*_ family completion. Negative: an English word that
    #     starts "gho" but is not a gho_ token.
    ("ghs_FAKEfake0123456789FAKEfake0123456789", "ghost_writer_mode_enabled"),
    # 16: Google API key (AIza + exactly 35). Negative: too short.
    ("AIzaSy0_-BcdSy0_-BcdSy0_-BcdSy0_-BcdSy0", "AIzaShortKey"),
    # 17: GitLab PAT (glpat-, exact 20-char body). Negative: a digit-bearing
    #     "glpat-" kebab slug (a {20,} superset matched it; exact length
    #     rejects it).
    ("glpat-" + ("FAKEfake0123456789" * 2)[:20], "glpat-form-builder-component-name-2026"),
    # 18: Hugging Face (hf_ + exactly 34, digit-guarded). Negative: a
    #     34-char letter-only run (no digit) directly after hf_.
    ("hf" + "_FAKEfake0123456789FAKEfake01234567", "hf" + "_abcdefghijklmnopqrstuvwxyzabcdefgh"),
    # 19: PyPI / TestPyPI macaroon token. Negative: the prefix without the
    #     fixed base64 header.
    (
        "pypi-AgEIcHlwaS5vcmcFAKEfake0123456789FAKEfake0123456789FAKEfake0123456789",
        "pypi-package-name-here",
    ),
    # 20-25: GHSA-h6g8-pjgf-2j99. Negatives: a placeholder or digit-free value.
    ("redis://:" + "s3cretpass9" + "@host:6379/0", "postgres://user:password@localhost/db"),
    ('{"client_secret": "' + "abc123def456" + '"}', "refresh_token: str"),
    ("GITHUB_TOKEN=" + "ghx1234567890abcdef", "GITHUB_TOKEN=${{ secrets.GITHUB_TOKEN }}"),
    (
        "aws_secret_access_key " + "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLE1KE",
        "aws_secret_access_key is stored in the vault",
    ),
    ("xapp-1-" + "A0123456789-1234567890-abcdef", "xapp is the app-level token prefix"),
    (
        "Authorization: Bearer " + "eyJhbGciOiJIUzI1NiJ9abc123",
        "Authorization: Bearer YOUR_ACCESS_TOKEN_HERE",
    ),
)


class TestJsPatternTranslation:
    """Parity + hard-reject contract for ``privacy.to_js_pattern``.

    The parity test (§1.5) recovers the issue-580 test-plan item
    "client-side regex matches a known API-key fixture" without needing
    a JS runtime: feeding the translated body + lifted flags through
    Python ``re`` is equivalent to running the original pattern, so a
    successful Python match guarantees an identical JS match.
    """

    def test_fixtures_cover_every_pattern(self):
        # Every DEFAULT_PATTERNS entry must have a paired positive/negative
        # fixture so the parity test below covers the whole set — a new
        # pattern cannot be added without its parity fixture (and a
        # contributor who appends a pattern but forgets the fixture fails
        # here rather than shipping an untranslated/untested entry).
        assert len(_PATTERN_FIXTURES) == len(privacy.DEFAULT_PATTERNS)

    @pytest.mark.parametrize(
        "idx,positive,negative",
        [(i, pos, neg) for i, (pos, neg) in enumerate(_PATTERN_FIXTURES)],
    )
    def test_translated_pattern_matches_original(self, idx, positive, negative):
        original = privacy.DEFAULT_PATTERNS[idx]
        body, flags = privacy.to_js_pattern(privacy._JS_PATTERN_OVERRIDES.get(original, original))

        original_re = re.compile(original)
        translated_re = re.compile(body, privacy.flags_str_to_re_flags(flags))

        # Positive fixture: same hits, same spans.
        orig_hits = [m.span() for m in original_re.finditer(positive)]
        trans_hits = [m.span() for m in translated_re.finditer(positive)]
        assert orig_hits == trans_hits, (
            f"Pattern {idx} hit-span parity broke on positive fixture {positive!r}: "
            f"original={orig_hits} translated={trans_hits}"
        )
        assert orig_hits, f"Pattern {idx} positive fixture {positive!r} did not hit"

        # Negative fixture: both reject identically.
        assert not original_re.search(negative), (
            f"Pattern {idx} positive-fixture mislabeled — negative {negative!r} actually hits"
        )
        assert not translated_re.search(negative)

    def test_module_constants_built_from_default_patterns(self):
        # JS_PATTERNS is computed once at import. Re-deriving it here
        # locks the pre-computation to the live translator.
        derived = tuple(
            {"pattern": body, "flags": flags}
            for body, flags in (
                privacy.to_js_pattern(privacy._JS_PATTERN_OVERRIDES.get(p, p))
                for p in privacy.DEFAULT_PATTERNS
            )
        )
        assert privacy.JS_PATTERNS == derived

    def test_only_the_jwt_rule_has_a_js_copy(self):
        # The linear-time server JWT rule uses possessive quantifiers, which
        # JS lacks, so the browser gets a copy written without them (#3271).
        # No other pattern may drift into an override unnoticed.
        assert privacy._JS_PATTERN_OVERRIDES == {privacy._JWT_RULE: privacy._JWT_RULE_JS}
        assert privacy._JWT_RULE in privacy.DEFAULT_PATTERNS
        idx = privacy.DEFAULT_PATTERNS.index(privacy._JWT_RULE)
        assert privacy.JS_PATTERNS[idx] == {"pattern": privacy._JWT_RULE_JS, "flags": ""}
        with pytest.raises(ValueError, match="possessive quantifier"):
            privacy.to_js_pattern(privacy._JWT_RULE)

    def test_sha_locks_serialization_choice(self):
        # SHA must match canonical JSON serialization (sort_keys + tight
        # separators). Computed from the live JS_PATTERNS so adding a
        # 10th pattern only fails parity tests, not this one — this
        # test locks the *serialization*, not the pattern set.
        expected = hashlib.sha256(
            json.dumps(
                privacy.JS_PATTERNS,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        assert privacy.JS_PATTERNS_SHA == expected

    @pytest.mark.parametrize(
        "bad_pattern,construct",
        [
            # ``construct`` is a regex (pytest ``match=``); escape backslashes.
            (r"\Afoo", r"\\A or \\Z anchor"),
            (r"foo\Z", r"\\A or \\Z anchor"),
            # Odd-length backslash run before ``A``/``Z``: the leading ``\\``
            # is a literal-backslash pair, the final ``\`` actively escapes
            # the next char. Real anchor — must still raise. Symmetric pair.
            (r"\\\Afoo", r"\\A or \\Z anchor"),
            (r"foo\\\Z", r"\\A or \\Z anchor"),
            ("foo(?i)bar", "mid-pattern inline flag group"),
            ("(?ix)foo", "verbose mode"),
            ("(?P<n>x)", "named group"),
            (r"(?#comment)x", r"inline comment \(\?#\.\.\.\)"),
            ("(?-i:x)", "inline flag negation"),
            ("a*+b", "possessive quantifier"),
            ("a++", "possessive quantifier"),
            ("a?+b", "possessive quantifier"),
            ("a{2,}+", "possessive quantifier"),
            ("a{2}+", "possessive quantifier"),
            ("a{,3}+", "possessive quantifier"),
            ("a{,}+", "possessive quantifier"),
            ("(?>ab)c", "atomic group"),
            ("(?:ab)*+c", "possessive quantifier"),
        ],
    )
    def test_hard_rejects_python_only_constructs(self, bad_pattern, construct):
        with pytest.raises(ValueError, match=construct):
            privacy.to_js_pattern(bad_pattern)

    @pytest.mark.parametrize(
        "pat",
        [
            r"foo\\Abar",  # run of 2: literal ``\`` + literal ``A``, no anchor
            r"foo\\Zbar",  # run of 2: literal ``\`` + literal ``Z``, no anchor
            r"foo\\\\Abar",  # run of 4: two literal-``\`` pairs + literal ``A``
        ],
    )
    def test_accepts_escaped_anchor_literals(self, pat):
        # Detector must distinguish ``\A``/``\Z`` (Python anchor) from
        # ``\\A``/``\\Z`` (escaped backslash + literal char). Issue #594.
        body, flags = privacy.to_js_pattern(pat)
        assert body == pat
        assert flags == ""

    @pytest.mark.parametrize(
        "pat",
        [
            r"\*+",  # literal ``*``, repeated
            r"a\++",  # literal ``+``, repeated
            "[*+]x",  # ``*+`` inside a class
            "[]*+]x",  # leading ``]`` is a class member, so the class runs on
            "[^]+]+x",  # same after ``^``; the trailing ``+`` is greedy
            "a+b*",
            "}+",  # a literal ``}``, repeated
            "a{not_a_count}+",  # ``{`` opens no quantifier, so ``}`` is literal
            "a{2}b+",
            "a{٢}+",  # a count takes ASCII digits only, so these braces are literal
            "(" * 250 + "a" + ")" * 250,  # deep nesting that ``re`` itself accepts
        ],
    )
    def test_accepts_possessive_lookalikes(self, pat):
        body, _flags = privacy.to_js_pattern(pat)
        assert body == pat

    def test_emitted_flags_are_jsregexp_compatible(self):
        # Each entry's flags is a (possibly empty) string of distinct
        # chars from the imsu subset (the only Python flags the
        # translator lifts; x is hard-rejected; g/y are JS-only and the
        # translator never emits them).
        allowed = set("imsu")
        for entry in privacy.JS_PATTERNS:
            flags = entry["flags"]
            assert len(flags) == len(set(flags)), (
                f"Duplicate flag chars in {flags!r} — JS rejects new RegExp(body, 'ii')"
            )
            assert set(flags) <= allowed, (
                f"Translator emitted unexpected flag in {flags!r}; allowed: {sorted(allowed)}"
            )


# ---------------------------------------------------------------------------
# #1488 — LTM-origin secret-class additions: per-pattern positive coverage +
# near-miss false-positive guards. Every token example is FAKE (embedded
# FAKE/EXAMPLE markers, never a live credential) but structurally correct
# against the provider format. The near-misses lock the FP-defense
# mechanisms (the T3BlbkFJ OpenAI marker, the digit-in-body lookaheads, and
# the exact-length anchors) so a future loosening of any pattern fails loudly.
# ---------------------------------------------------------------------------

_NEW_PATTERN_POSITIVES = [
    # OpenAI modern (T3BlbkFJ-anchored): proj / svcacct / admin.
    "sk-proj-FAKE0aaaa1111bbbb2222cccc3333T3Blbk" + "FJEXAMPLE0dddd4444eeee5555ffff6666",
    "sk-svcacct-FAKE_svc-0123456789aaaaaaaaaaaaaaaaaT3Blbk"
    + "FJEXAMPLE_only-9876543210bbbbbbbbbbbbbbbbb",
    "sk-admin-FAKE0not0real0123456789aaaaaaaaaaaaaaaaaaaaT3Blbk"
    + "FJEXAMPLE0only0987654321bbbbbbbbbbbbbbbbbbbb",
    # Anthropic: api03 / admin01 (exact 93-char body + AA terminal). oat01
    # is intentionally NOT covered (no canonical shape — see privacy.py).
    "sk-ant-api03-" + ("FAKEfake0123456789" * 6)[:93] + "AA",
    "sk-ant-admin01-" + ("FAKEfake0123456789" * 6)[:93] + "AA",
    # GitHub gh*_ family (gho / ghu / ghs / ghr), each 36-char base62 body.
    "gho_FAKEfake0123456789FAKEfake0123456789",
    "ghu_FAKEfake0123456789FAKEfake0123456789",
    "ghs_FAKEfake0123456789FAKEfake0123456789",
    "ghr_FAKEfake0123456789FAKEfake0123456789",
    # Google API key: AIza + exactly 35.
    "AIzaSy0_-BcdSy0_-BcdSy0_-BcdSy0_-BcdSy0",
    # GitLab PAT (exact 20-char body).
    "glpat-" + ("FAKEfake0123456789" * 2)[:20],
    # Hugging Face: hf_ + exactly 34.
    "hf" + "_FAKEfake0123456789FAKEfake01234567",
    # PyPI (prod) + TestPyPI (test) macaroon tokens.
    "pypi-AgEIcHlwaS5vcmcFAKEfake0123456789FAKEfake0123456789FAKEfake0123456789",
    "pypi-AgENdGVzdC5weXBpLm9yZwFAKEfake0123456789FAKEfake0123456789FAKEfake0123456789",
]

_NEW_PATTERN_NEAR_MISSES = [
    # OpenAI: the sk-<class>- prefix but no T3BlbkFJ marker (kebab slug).
    "sk-proj-some-feature-branch-name-without-any-marker-here",
    "sk-admin-dashboard-component-wrapper-container-element",
    # OpenAI: the marker present but no sk-<class>- prefix.
    "a sentence that happens to mention T3BlbkFJ as base64 of OpenAI here",
    # OpenAI: marker present but the post-marker segment runs past the {200}
    # cap into more token chars — the trailing terminal guard rejects the
    # over-long run (a bare capped greedy matched its first 200 chars).
    "sk-proj-" + "a" * 20 + "T3BlbkFJ" + "b" * 200 + "-followup-doc",
    # Anthropic: infix shape but not the exact 93-char + AA token body
    # (kebab slugs, with and without digits — the digit-bearing one is the
    # case a digit-guard alone would have let through).
    "sk-ant-colony-simulation-readme-design-notes",
    "sk-ant-api03-readme-design-notes-only-letters-here",
    "sk-ant-api03-release-notes-2026-migration-guide",
    # Anthropic: a full 93-char body ending in the "AA" marker but followed
    # by a token char (-). A bare \b terminal would accept "AA-"; the
    # (?![A-Za-z0-9_-]) terminal rejects it.
    "sk-ant-api03-" + "x" * 93 + "AA-followup-doc",
    # Anthropic: 'api' not followed by two digits.
    "sk-ant-api-gateway-architecture-doc",
    # GitHub: a word starting with the prefix letters, not a token.
    "ghost_writer_mode_enabled_for_the_editor",
    "the ghs_ prefix is mentioned but not a token",
    "gho_tooShort",
    # Google: too short, and prefix inside an identifier (no word boundary).
    "AIzaShort",
    "MosaicAIzaPrefixedInsideAnIdentifierWordBoundaryFails",
    # GitLab: 'glpat-' kebab slugs (with and without digits) and 'glpattern'
    # (no hyphen) — none is the exact 20-char token body. The digit-bearing
    # slugs are the cases a digit-guard alone would have let through.
    "glpat-form-builder-component-name-no-digits",
    "glpat-form-builder-component-name-2026",
    "glpat-release-2026-secret-scanner-doc",
    "glpattern-matching-utility-helper-module",
    # Hugging Face: identifier (underscore breaks the run) + a 34-letter
    # no-digit run directly after hf_.
    "hf_hidden_states_from_the_transformer",
    "hf" + "_abcdefghijklmnopqrstuvwxyzabcdefgh",
    # PyPI: the prefix without the fixed macaroon header.
    "pypi-package-upload-instructions-doc",
    "pypi-AgSomethingElseEntirelyNotTheRealHeader1234567890abcdefghij",
]


#: Number of LTM-origin rules (#1488), just before the GHSA-h6g8 tier.
_LTM_ORIGIN_COUNT = 7
#: Number of LTM-origin rules (GHSA-h6g8-pjgf-2j99) at the end of ``DEFAULT_PATTERNS``.
_H6G8_COUNT = 6


def _pattern_index_containing(fragment: str) -> int:
    (index,) = [i for i, p in enumerate(privacy.DEFAULT_PATTERNS) if fragment in p]
    return index


class TestNewSecretPatterns1488:
    @pytest.mark.parametrize("sample", _NEW_PATTERN_POSITIVES)
    def test_new_pattern_positive_hits(self, sample):
        assert privacy.scan(sample), f"FAKE token shape must be redacted: {sample[:40]!r}"

    @pytest.mark.parametrize("text", _NEW_PATTERN_NEAR_MISSES)
    def test_new_pattern_near_miss_does_not_hit(self, text):
        # The contract is "no false positive from the #1488 additions". They
        # are the tail of the tuple — STM forward-syncs land ahead of them —
        # so they are counted from the end rather than from a fixed index
        # that every forward-sync moves. A near-miss may legitimately stay
        # clean of the earlier rules too, but those are pinned elsewhere;
        # here we isolate the new set so a future loosening surfaces
        # precisely.
        end = len(privacy.DEFAULT_PATTERNS) - _H6G8_COUNT
        first = end - _LTM_ORIGIN_COUNT
        offending = [h.pattern_index for h in privacy.scan(text) if first <= h.pattern_index < end]
        assert not offending, f"#1488 pattern(s) {offending} false-positived on {text[:50]!r}"

    def test_ghp_still_covered_by_legacy_not_duplicated(self):
        # ghp_ stays the legacy sk-/ghp_/xox rule's job; the new gh[ousr]_
        # pattern deliberately excludes 'p' to avoid a duplicate hit. Locks
        # the dedup intent + guards against the change accidentally dropping
        # ghp_ coverage. Both rules are looked up by content, since every
        # forward-sync shifts their indices.
        legacy = _pattern_index_containing("ghp_")
        family = _pattern_index_containing("gh[ousr]_")
        ghp = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # ghp_ + 36 base62
        idxs = {h.pattern_index for h in privacy.scan(ghp)}
        assert legacy in idxs, "ghp_ must still be caught by the legacy sk-/ghp_/xox rule"
        assert family not in idxs, "gh[ousr]_ must exclude 'p' — no duplication"


class TestDeclaredExemption:
    """Per-file declared exemption — ADR-0006 Axis E.5 / issue #2076.

    A file that documents the redaction patterns can declare
    ``redaction: documents-patterns`` in its frontmatter; the indexer passes
    that declaration here. What the guard does with it is the whole security
    boundary, so the decision matrix is pinned row by row.
    """

    DECL = "documents-patterns"
    # Label-shaped hits: the two broad unquoted rules a note documenting the
    # patterns actually trips.
    LABEL_ONLY = "The pattern is api_key= followed by a value, or password: foo."
    # Not exemptible under any declaration.
    TOKEN = "sk-" + "a" * 24
    QUOTED_JSON = '{"password": "hunter2"}'

    @pytest.fixture(autouse=True)
    def _reset(self):
        privacy.reset_for_tests()
        yield
        privacy.reset_for_tests()

    def test_allowlist_is_pinned_by_value_and_lives_in_the_pattern_set(self):
        # Two independent halves, because either alone is a false pass.
        #
        # (a) Exact equality against the literals. Membership + count would
        # still pass if the allowlist were written as ``DEFAULT_PATTERNS[0:2]``
        # and an STM resync moved a *token* rule into those slots — silently
        # making it exemptible. The declaration's blast radius is defined by
        # these two strings, so the test names them.
        assert privacy.EXEMPTIBLE_DOC_PATTERNS == (
            r"(?i)(api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]",
            r"(?i)(password|passwd|pwd)\s*[:=]",
        )
        # (b) Both are still live rules. If a resync edits either one, the
        # allowlist would quietly stop matching anything and every declared
        # file would block; failing here says which rule moved.
        for pattern in privacy.EXEMPTIBLE_DOC_PATTERNS:
            assert pattern in privacy.DEFAULT_PATTERNS

    def test_covers_fails_closed_when_no_allowlist_entry_is_live(self, monkeypatch):
        # The defensive arm of (b): if a sync ever leaves the allowlist with
        # no live counterpart, an exemption must refuse, not sail through on
        # an empty comparison set.
        monkeypatch.setattr(privacy, "EXEMPTIBLE_DOC_PATTERNS", ("(?i)nothing-matches-this",))
        hits = privacy.scan(self.LABEL_ONLY)
        assert hits
        assert privacy.exemption_covers(hits) is False

    def test_label_only_content_is_exempted(self):
        result = privacy.enforce_write_guard(
            self.LABEL_ONLY, surface="index", declared_exemption=self.DECL
        )
        assert result.decision == "exempted"
        assert privacy.snapshot()["outcomes"]["exempted"] == 1

    def test_clean_content_still_passes(self):
        result = privacy.enforce_write_guard(
            "nothing sensitive here", surface="index", declared_exemption=self.DECL
        )
        assert result.decision == "pass"
        assert privacy.snapshot()["outcomes"]["exempted"] == 0

    @pytest.mark.parametrize("extra", [TOKEN, QUOTED_JSON])
    def test_mixed_hits_stay_blocked(self, extra):
        # The bound that keeps a standing exemption from becoming an ingest
        # path: a real token — or a serialized credential the quoted-JSON rule
        # exists for — re-blocks the file even though it also documents the
        # label patterns.
        result = privacy.enforce_write_guard(
            f"{self.LABEL_ONLY}\n{extra}\n", surface="index", declared_exemption=self.DECL
        )
        assert result.decision == "blocked"
        assert privacy.snapshot()["outcomes"]["exempted"] == 0

    def test_non_label_hit_alone_stays_blocked(self):
        result = privacy.enforce_write_guard(
            self.TOKEN, surface="index", declared_exemption=self.DECL
        )
        assert result.decision == "blocked"

    def test_quoted_json_credential_is_not_exemptible(self):
        # Pinned separately from the mixed case: the quoted-JSON label rule is
        # deliberately outside EXEMPTIBLE_DOC_PATTERNS because an arbitrary
        # password matches no provider-token pattern, so nothing else would
        # catch it.
        result = privacy.enforce_write_guard(
            self.QUOTED_JSON, surface="index", declared_exemption=self.DECL
        )
        assert result.decision == "blocked"

    def test_project_shared_is_hard_refused(self):
        # ADR-0011 §5: the declaration has the same ceiling as force_unsafe —
        # git history cannot be retracted.
        result = privacy.enforce_write_guard(
            self.LABEL_ONLY,
            surface="index",
            scope="project_shared",
            declared_exemption=self.DECL,
        )
        assert result.decision == "blocked_project_shared"
        assert privacy.snapshot()["outcomes"]["blocked_project_shared"] == 1
        assert privacy.snapshot()["outcomes"]["exempted"] == 0

    def test_force_unsafe_wins_when_both_are_set(self):
        result = privacy.enforce_write_guard(
            self.LABEL_ONLY,
            surface="index",
            force_unsafe=True,
            declared_exemption=self.DECL,
        )
        assert result.decision == "bypassed"

    @pytest.mark.parametrize("value", [None, "", "true", "documents_patterns", "yes"])
    def test_unrecognised_declaration_values_do_not_exempt(self, value):
        result = privacy.enforce_write_guard(
            self.LABEL_ONLY, surface="index", declared_exemption=value
        )
        assert result.decision == "blocked"

    def test_record_outcome_false_suppresses_counters_and_audit(self, caplog):
        # ``preview_redaction_decision`` (mm memory doctor) asks the question
        # read-only: a diagnostic must not look like a write in the audit
        # trail.
        with caplog.at_level(logging.WARNING):
            result = privacy.enforce_write_guard(
                self.LABEL_ONLY,
                surface="memory_doctor",
                declared_exemption=self.DECL,
                record_outcome=False,
            )
        assert result.decision == "exempted"
        assert privacy.snapshot()["outcomes"]["exempted"] == 0
        assert "redaction exemption" not in caplog.text


class TestExemptionAudit:
    """The exemption audit line names the mechanism *and* the outcome.

    ``emit_bypass_audit`` hard-codes ``force_unsafe=True``; reusing it for a
    declaration would report a mechanism nobody used, and a refused
    declaration would look identical to an honoured one.
    """

    DECL = "documents-patterns"
    SECRET_LABEL = "api_key=AKIATESTKEY1234567890"

    @pytest.fixture(autouse=True)
    def _reset(self):
        privacy.reset_for_tests()
        yield
        privacy.reset_for_tests()

    def test_honoured_declaration_logs_decision_and_mechanism(self, caplog):
        with caplog.at_level(logging.WARNING):
            privacy.enforce_write_guard(
                self.SECRET_LABEL,
                surface="index",
                declared_exemption=self.DECL,
                audit_context={"path": "/notes/redaction.md"},
            )
        assert "redaction exemption declared in file" in caplog.text
        assert "decision=exempted" in caplog.text
        assert "documents-patterns" in caplog.text
        assert "/notes/redaction.md" in caplog.text
        assert "force_unsafe" not in caplog.text

    def test_refused_declaration_is_as_visible_as_an_honoured_one(self, caplog):
        with caplog.at_level(logging.WARNING):
            privacy.enforce_write_guard(
                f"{self.SECRET_LABEL}\nsk-{'a' * 24}\n",
                surface="index",
                declared_exemption=self.DECL,
            )
        assert "decision=blocked" in caplog.text
        assert "exemption_refused='uncovered_pattern'" in caplog.text

    def test_project_shared_refusal_names_the_declaration_not_the_valve(self, caplog):
        with caplog.at_level(logging.WARNING):
            privacy.enforce_write_guard(
                self.SECRET_LABEL,
                surface="index",
                scope="project_shared",
                declared_exemption=self.DECL,
            )
        assert "decision=blocked_project_shared" in caplog.text
        assert "blocked_scope='project_shared'" in caplog.text
        # The valve was not used, so the valve's line must not be emitted.
        assert "redaction bypass via force_unsafe=True" not in caplog.text

    def test_matched_bytes_never_reach_the_audit_line(self, caplog):
        secret = "api_key=AKIATESTKEY1234567890"
        with caplog.at_level(logging.WARNING):
            privacy.enforce_write_guard(
                secret,
                surface="index",
                declared_exemption=self.DECL,
                audit_context={"path": f"/notes/{secret}.md"},
            )
        assert "AKIATESTKEY1234567890" not in caplog.text
        assert privacy._AUDIT_REDACTED_MARKER in caplog.text


class TestProjectSharedConfirmationAudit:
    """The Gate B consent line — ADR-0011 §5's ``project_shared.confirmed_via``.

    Gate A's refusal has been audited since ADR-0011 shipped; the consent
    half was specified and never emitted (#2306). These pin the shape an
    operator query depends on, and the two decisions that shape carries:
    the line records consent rather than a landed write, and it is a log
    line rather than a counter.
    """

    SECRET = "AKIATESTKEY1234567890"

    @pytest.fixture(autouse=True)
    def _reset(self):
        privacy.reset_for_tests()
        yield
        privacy.reset_for_tests()

    @staticmethod
    def _line(caplog) -> str:
        return next(
            (
                r.getMessage()
                for r in caplog.records
                if "project_shared consent recorded" in r.getMessage()
            ),
            "",
        )

    def test_line_carries_the_adr_named_confirmed_via_field(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(surface="mem_add", mechanism="param")
        assert "project_shared.confirmed_via=mem_add" in self._line(caplog)

    def test_line_carries_mechanism_and_defaults_action_to_write(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(surface="cli_mm_add", mechanism="flag")
        line = self._line(caplog)
        assert "mechanism=flag" in line
        assert "action=write" in line

    def test_action_override_is_rendered(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface="mem_delete", mechanism="param", action="delete"
            )
        line = self._line(caplog)
        assert "action=delete" in line
        assert "action=write" not in line

    def test_emits_warning_on_the_privacy_logger(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(surface="web_api_add", mechanism="request")
        rec = next(r for r in caplog.records if "project_shared consent recorded" in r.getMessage())
        assert rec.name == "memtomem.privacy"
        assert rec.levelno == logging.WARNING

    def test_context_is_repr_quoted_after_the_action_field(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface="cli_context_move",
                mechanism="flag",
                action="move",
                audit_context={"name": "reviewer", "entries": 3},
            )
        line = self._line(caplog)
        assert "name='reviewer'" in line
        assert "entries=3" in line
        assert line.index("action=move") < line.index("name=")

    @pytest.mark.parametrize("ctx", [None, {}, {"name": "reviewer"}])
    def test_no_double_comma_artefact_with_or_without_context(self, caplog, ctx):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface="mem_add", mechanism="param", audit_context=ctx
            )
        line = self._line(caplog)
        assert ", , " not in line
        assert line.endswith(")")

    def test_secret_shaped_context_value_is_redacted(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface="mem_add",
                mechanism="param",
                audit_context={"name": f"api_key={self.SECRET}"},
            )
        assert self.SECRET not in caplog.text
        assert privacy._AUDIT_REDACTED_MARKER in self._line(caplog)

    def test_long_context_value_is_truncated(self, caplog):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface="mem_add", mechanism="param", audit_context={"name": "x" * 5000}
            )
        line = self._line(caplog)
        assert "...(truncated)" in line
        assert len(line) < 1000

    def test_action_is_sanitized_too(self, caplog):
        """Every interpolated value, not just the context ones.

        No caller builds ``action`` from input today; the sanitizer is
        here so a future one cannot make the audit line the leak.
        """
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface="mem_add", mechanism="param", action=f"api_key={self.SECRET}"
            )
        assert self.SECRET not in caplog.text
        assert f"action={privacy._AUDIT_REDACTED_MARKER}" in self._line(caplog)

    def test_surface_itself_is_sanitized(self, caplog):
        """A surface built from user input must not turn the line into the leak."""
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(
                surface=f"web:api_key={self.SECRET}", mechanism="request"
            )
        assert self.SECRET not in caplog.text
        marker = privacy._AUDIT_REDACTED_MARKER
        assert f"project_shared.confirmed_via={marker}" in self._line(caplog)

    @pytest.mark.parametrize("mechanism", ["yes", "", "FLAG", "cli"])
    def test_unknown_mechanism_raises_before_logging(self, caplog, mechanism):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            with pytest.raises(ValueError, match="mechanism"):
                privacy.emit_project_shared_confirmation(surface="mem_add", mechanism=mechanism)
        assert self._line(caplog) == ""

    @pytest.mark.parametrize("mechanism", sorted(privacy.CONSENT_MECHANISMS))
    def test_every_declared_mechanism_is_accepted(self, caplog, mechanism):
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(surface="mem_add", mechanism=mechanism)
        assert f"mechanism={mechanism}" in self._line(caplog)

    def test_consent_does_not_touch_the_redaction_counters(self, caplog):
        """The no-counter decision, pinned. ``_VALID_OUTCOMES`` labels the
        outcome of a content scan; a consent is not a scan, and counting it
        would break the per-scan reading of ``mem_add_redaction_stats``.
        """
        before = privacy.snapshot()
        with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
            privacy.emit_project_shared_confirmation(surface="mem_add", mechanism="param")
        assert privacy.snapshot() == before

    def test_outcome_labels_are_unchanged_by_this_feature(self):
        assert privacy._VALID_OUTCOMES == (
            "blocked",
            "pass",
            "bypassed",
            "blocked_project_shared",
            "exempted",
        )


# GHSA-h6g8-pjgf-2j99: credentials in URL userinfo and under labels the older
# rules do not name. Values are filler with a digit, never real secrets.
_H6G8_POSITIVES = [
    "postgresql://admin:" + "Pa55w0rdX" + "@host:5432/db",
    "redis://:" + "s3cretpass9" + "@host:6379/0",
    "https://deploy:" + "ghx9AbCdEf12" + "@host/repo.git",
    '{"client_secret": "' + "abc123def456" + '"}',
    '{"x-api-key": "' + "k9k9k9k9k9" + '"}',
    '{"refresh_token": "' + "rt_1a2b3c4d5e" + '"}',
    "X-Api-Key: " + "k9k9k9k9k9",
    "client_secret=" + "abcd1234efgh",
    "auth_token: " + "tok9tok9tok9",
    "GITHUB_TOKEN=" + "ghx1234567890abcdef",
    "API_TOKEN='" + "tok_9a8b7c6d" + "'",
    "WEBHOOK_SECRET=" + "whs3cr3tvalue",
    "aws_secret_access_key " + "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLE1KE",
    "xapp-1-" + "A0123456789-1234567890-abcdef",
    "xoxe.xoxp-1-" + "Mi0yLTEyMzQ1Ng",
    "xoxe-1-" + "My0xLTEyMzQ1Ng",
    "Authorization: Bearer " + "eyJhbGciOiJIUzI1NiJ9abc123",
    # Characters a real password can hold, and a digit late in a long value.
    "postgres://u:" + "Abcd1234$" + "@host/db",
    "postgres://u:" + "Abcd1234*" + "@host/db",
    "x://u:" + "a" * 201 + "1@h",
    "client_secret=" + "a" * 201 + "1",
    # Quoted header keys and values (YAML, JSON).
    'Authorization: "Bearer ' + "aaaaaaaaaaaaaaaaaaa1" + '"',
    '{"Authorization":"Bearer ' + "aaaaaaaaaaaaaaaaaaa1" + '"}',
    "AUTHORIZATION: BEARER " + "aaaaaaaaaaaaaaaaaaa1",
    # Pretty-printed JSON: the value on the line after the key.
    '{"client_secret":\n "' + "abc12345" + '"}',
    '{"Authorization":\n "Bearer ' + "aaaaaaaaaaaaaaaaaaa1" + '"}',
    # A secret followed by a note in parentheses: only a value that runs straight
    # into "(" is read as a function call, so a spaced call is still flagged.
    "client_secret = " + "abcd1234" + " (rotated)",
    # Passwords that only start like a placeholder.
    "postgres://u:" + "$abc!123456" + "@host/db",
    "postgres://u:" + "${NAME}Abcd1234" + "@host/db",
]

# Shapes the new rules must leave alone: placeholders, values without a digit,
# type annotations, templated values, and URLs with no password.
_H6G8_NEAR_MISSES = [
    "postgres://user:password@localhost/db",
    "postgres://user:<pw>@host/db",
    "postgres://user:${PGPASSWORD}@host/db",
    "redis://:***@host:6379",
    "ssh://git@github.com/org/repo.git",
    "http://localhost:8080/path?next=a@b",
    "https://user@example.com/x",
    "refresh_token: str",
    "client_secret = None",
    "auth_token=changeme",
    "GITHUB_TOKEN=${{ secrets.GITHUB_TOKEN }}",
    "API_TOKEN=$API_TOKEN",
    "WEBHOOK_SECRET=<your-secret>",
    "PAGE_TOKEN=nextpagecursor",
    "aws_secret_access_key is stored in the vault",
    "xapp is the app-level token prefix",
    "Authorization: Bearer <token>",
    "Authorization: Bearer YOUR_ACCESS_TOKEN_HERE",
    # A URL whose "password" would run across JSON string boundaries.
    '{"url":"http://localhost:8080","email":"a@example.invalid"}',
    # Whole-placeholder passwords.
    "postgres://u:$PGPASS@h",
    "redis://:********@h",
    "postgres://u:{{password}}@h",
    # A 40-character AWS value with no digit (the accepted miss).
    "aws_secret_access_key " + "a" * 40,
    # Characters Python and the browser read differently, kept out of both:
    # a non-ASCII digit, NEL and BOM as whitespace. (Case folding of letters
    # such as a dotless i still differs, as for the older ``(?i)`` rules.)
    "xapp-\u0661-aaaaaaaaaa",
    "client_secret\u0085=abcd1234",
    "client_secret\ufeff=abcd1234",
    # A value that is code, not a secret.
    "refresh_token=uuid.uuid4().hex",
    "client_secret = base64.b64encode(raw).decode()",
    "API_TOKEN=base64.b64encode(raw)",
    # Non-ASCII in a URL password (a browser counts an emoji as two units).
    "postgres://u:\U0001f600\U0001f600\U0001f600\U0001f6001@h",
    # The accepted miss: a value read for 256 characters whose digit comes later.
    "client_secret=" + "a" * 300 + "1",
]


def _h6g8_indexes(text: str) -> set[int]:
    first = len(privacy.DEFAULT_PATTERNS) - _H6G8_COUNT
    return {h.pattern_index for h in privacy.scan(text) if h.pattern_index >= first}


class TestPatternsH6g8:
    @pytest.mark.parametrize("sample", _H6G8_POSITIVES)
    def test_each_form_is_caught_by_a_new_rule(self, sample):
        assert _h6g8_indexes(sample), f"not caught by the new rules: {sample[:30]!r}"

    @pytest.mark.parametrize("text", _H6G8_NEAR_MISSES)
    def test_placeholders_and_annotations_are_left_alone(self, text):
        assert not _h6g8_indexes(text), f"new rule false-positived on {text!r}"

    def test_the_rules_that_read_a_bounded_value_are_marked(self):
        # Session tracing extends these hits to the end of the token run.
        marked = {privacy.DEFAULT_PATTERNS[i] for i in privacy.BOUNDED_VALUE_RULES}
        assert len(marked) == 3
        assert any("client[_-]?secret" in p for p in marked)
        assert any("_(?:TOKEN|SECRET)" in p for p in marked)
        assert any("bearer" in p for p in marked)

    def test_every_new_rule_is_used(self):
        first = len(privacy.DEFAULT_PATTERNS) - _H6G8_COUNT
        used = set().union(*(_h6g8_indexes(s) for s in _H6G8_POSITIVES))
        assert used == set(range(first, len(privacy.DEFAULT_PATTERNS)))

    def test_every_new_rule_translates_for_the_browser(self):
        for pattern in privacy.DEFAULT_PATTERNS[-_H6G8_COUNT:]:
            body, flags = privacy.to_js_pattern(pattern)
            assert not re.match(r"\(\?[aimsux]+\)", body) and set(flags) <= {"i"}
            # Spelled-out whitespace and digits: ``\s`` and ``\d`` mean different
            # sets in Python and in a browser RegExp.
            assert "\\s" not in body and "\\d" not in body

    @pytest.mark.parametrize(
        "text",
        [
            "a" * 40_000,
            "x://" + "b" * 40_000,
            "x://u:" + "1" * 40_000,
            "A" * 40_000,
            "A_" * 20_000,
            "client_secret=" + "1" * 40_000,
            "authorization: bearer " + "1" * 40_000,
        ],
        ids=["letters", "scheme", "password-run", "upper", "upper-underscore", "label", "bearer"],
    )
    def test_long_runs_scan_in_linear_time(self, text):
        """8x the input must take well under 64x the time (best of five runs)."""
        import time

        def best(sample: str) -> float:
            times = []
            for _ in range(5):
                start = time.perf_counter()
                privacy.scan(sample)
                times.append(time.perf_counter() - start)
            return min(times)

        small = text[: len(text) // 8]
        assert best(text) / best(small) < 30

    @pytest.mark.parametrize(
        "unit",
        [
            "client_secret=/",
            "A_TOKEN=/",
            "authorization: bearer /",
            "x://u:/",
            "x://u:a",
            "aws_secret_access_key ",
            "xoxe-1-",
        ],
    )
    @pytest.mark.parametrize("scanner", ["scan", "scan_with_escape_views"])
    def test_a_label_repeated_inside_its_own_value_scans_in_linear_time(self, unit, scanner):
        """Each start reads a bounded value, so a run of labels is not re-read per label."""
        import time

        scan = getattr(privacy, scanner)

        def best(n: int) -> float:
            text = unit * n + r"\u0041"
            times = []
            for _ in range(3):
                start = time.perf_counter()
                scan(text)
                times.append(time.perf_counter() - start)
            return min(times)

        assert best(8_000) / best(1_000) < 30
