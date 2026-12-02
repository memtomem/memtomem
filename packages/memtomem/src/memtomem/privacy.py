"""Content redaction guard at the LTM trust boundary.

The pattern set has three provenance tiers, all secret-class only. This
module's first 20 secret-class patterns are byte-identical to memtomem-stm
``proxy/privacy.py:CREDENTIAL_PATTERNS`` as of memtomem-stm#1378, which
mirrored the ASCII word boundaries of #3298 (see the note above
``DEFAULT_PATTERNS``); the last 6 (tier 3) are ahead of it.

1. **STM-synced subset** (13 patterns) — originally mirrored from
   memtomem-stm; the AWS secret-material label rule (memtomem-stm#553),
   the general quoted-JSON label rule (memtomem-stm#562), and the
   x-amz-security-token wire-label rule (memtomem-stm#561) are the
   STM-origin additions forward-synced after the #1491 reverse mirror.
   The reference above tracks the STM change this module is
   audited-consistent with (history: ``a98636e`` -> ``3e585b5`` ->
   ``8c884cb`` -> ``5ab5467`` -> ``67689db`` -> GHSA-3v6c-9qpg-gf63 ->
   GHSA-mf67-ghgq-cv54 -> memtomem-stm#1378).
   STM's full set also carries PII patterns
   (email, etc.); those are excluded here by design because PII false
   positives on prose ingress would be unworkable — they live in STM's
   separate ``PII_PATTERNS`` list.

2. **LTM-origin additions** (7 patterns, issue #1488) — secret-class
   provider-token patterns added at this trust boundary first, ahead of
   STM, then mirrored back into STM's ``CREDENTIAL_PATTERNS`` for routing
   coherence (reverse sync, #1491 / memtomem-stm#549). The two sets matched
   after that sync; whenever LTM is ahead of STM again, the difference lasts
   until the next reverse sync lands.

3. **LTM-origin additions** (6 patterns, GHSA-h6g8-pjgf-2j99) — URL
   userinfo, OAuth / API-key labels, ``*_TOKEN=`` / ``*_SECRET=``
   assignments, an AWS secret after its label without a separator, Slack
   ``xapp-`` / ``xoxe-`` tokens, and bearer tokens. Each needs a value with a
   digit (see the comment above them). Awaiting the reverse mirror into STM.

Redaction at the LTM ingress is the trust boundary where blocking
semantics demand a tight false-positive profile.

Sync rule (asymmetric):

- STM additions of secret-class patterns (provider tokens, key formats,
  PEM-style headers, etc.) require sync into this module + a SHA bump in
  this docstring.
- LTM-origin secret-class additions (tier 2 above) flow the OTHER way:
  they should be mirrored into STM's ``CREDENTIAL_PATTERNS`` for routing
  coherence, but LTM does not block on that — the trust boundary tightens
  here first.
- STM additions of PII-class patterns (email, phone, name, address, etc.)
  do NOT auto-sync. Including any new PII-class pattern here requires a
  separate decision pass — the false-positive profile in prose ingress is
  fundamentally different from STM's compression-routing use, and a PII
  block default would force ``force_unsafe=True`` on most legitimate
  contact / meeting / conversation notes.

This module is the LTM-side trust boundary. STM's content scanner is a
routing signal only; if STM is bypassed (direct agent → LTM call), the
redaction guard here still applies. STM-bypass is not safety-bypass.

ADR-0011 outcomes:

- ``blocked_project_shared`` is LTM-only. STM has no scope axis (every
  STM-routed write lands in user-tier-equivalent storage), so this
  outcome does **not** auto-sync upstream. Future maintainers should
  not extend STM's privacy.py with a mirror outcome — keep STM and LTM
  on separate decision vocabularies for this dimension.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import re._parser as _re_parser
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from re._constants import ATOMIC_GROUP, POSSESSIVE_REPEAT
from threading import Lock
from typing import TypedDict

logger = logging.getLogger(__name__)

# The JWT rule as it stood before GHSA-rr87-p3f8-qhxj. It tried a start after
# every ``-`` in a run of segment characters, and each start scanned to the end
# of the run, so ``eyJ-`` repeated cost quadratic time. ``_JWT_RULE`` replaces
# it in ``DEFAULT_PATTERNS``; this text stays as the reference ``_jwt_old_start``
# reproduces and the tests compare both rules against.
_JWT_RULE_OLD = (
    r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])"
)
# Same tokens as ``_JWT_RULE_OLD`` — the same yes/no answer, match count and
# match ends — in linear time. The first segment does not run past another
# start that has 8 characters after it: such a start shares the rest of the
# match, so it is left to decide. A match can therefore begin at a later
# ``eyJ`` in the same run, with the same end; ``scan()`` moves it back. The
# segment is consumed a word-character run at a time and possessively, so no
# backtracking state builds up. Only a ``.`` may follow it, and giving
# characters back never exposes one. Byte-identical to memtomem-stm's rule.
_JWT_RULE = (
    r"(?<![A-Za-z0-9_])eyJ(?=[A-Za-z0-9_-]{8})[A-Za-z0-9_]*+"
    r"(?:-(?!eyJ[A-Za-z0-9_-]{8})[A-Za-z0-9_]*+)*+"
    r"\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])"
)
# ``_JWT_RULE`` for the browser, which has no possessive quantifiers. Each
# ``X*+`` is written ``(?=(X*))\N``: a lookahead is atomic in JavaScript, so
# what it captured is never given back, and the backreference consumes exactly
# that. The ``*+`` inside the repeated group needs no rewrite: nothing follows
# the group inside its lookahead, so the first, greedy path is the one kept.
_JWT_RULE_JS = (
    r"(?<![A-Za-z0-9_])eyJ(?=[A-Za-z0-9_-]{8})(?=([A-Za-z0-9_]*))\1"
    r"(?=((?:-(?!eyJ[A-Za-z0-9_-]{8})[A-Za-z0-9_]*)*))\2"
    r"\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])"
)

# Patterns are secret-class only. See module docstring for sync rule.
#
# Token boundaries are written as ASCII lookarounds, never ``\b``. Python's
# ``\b`` counts every Unicode letter and digit as a word character, so a token
# written against Hangul, kana or Han text (a key id with a Korean particle
# attached) has no boundary there and ``\b`` misses it (#3298).
# ``(?<![A-Za-z0-9_])`` in front and ``(?![A-Za-z0-9_])`` behind are what
# ``\b`` means over ASCII, which is also what the browser's engine does with
# ``\b``. After a class that includes ``-`` the trailing form is
# ``(?<=[A-Za-z0-9_])(?![A-Za-z0-9_])``, so the match still ends at a word
# character. ``re.ASCII`` is not the fix: ``\s`` and ``(?i)`` are
# Unicode-aware on purpose, and an ideographic space between a label and its
# ``=`` has to keep matching.
#: Printable ASCII the userinfo rule below allows before and after the ``:``:
#: no whitespace, string quotes (``"'`` and backtick) or ``/?#@``, and no ``:``
#: in the user.
_URL_BEFORE_COLON = r"[\x21\x24-\x26\x28-\x2E\x30-\x39\x3B-\x3E\x41-\x5F\x61-\x7E]"
_URL_AFTER_COLON = r"[\x21\x24-\x26\x28-\x2E\x30-\x3E\x41-\x5F\x61-\x7E]"

DEFAULT_PATTERNS: tuple[str, ...] = (
    r"(?i)(api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]",
    r"(?i)(password|passwd|pwd)\s*[:=]",
    # Quoted-JSON / dict-repr forms of the generic labels above (STM-origin;
    # forward-synced from memtomem-stm#562). The two label rules end in
    # ``\s*[:=]``, and a quoted key's closing quote sits between the label
    # and the colon — ``"password": "hunter2"``, ``"api_key": "sk-…"``,
    # ``"accessToken": "ya29.…"``, ``{'password': 'hunter2'}`` match none
    # of them — and JSON-serialized credentials are exactly what a pasted
    # ``docker inspect`` / ``kubectl get secret -o json`` / DB-config note
    # carries. Same FP-guard shape as the AWS rule below: the quote must
    # sit DIRECTLY on both sides of the label and the value must open as a
    # string, so a JSON-Schema property (``"access_token": {"type"…`` —
    # object value), an identifier that merely embeds a label
    # (``"my_api_key_name": …``), and a prefixed key (``"tools.api_key": …``)
    # never fire. The ``[_-]?`` separator is optional, so camelCase JSON
    # keys (``"apiKey"``, ``"accessToken"``) match under ``(?i)``. ``pwd``
    # is deliberately NOT in this vocabulary (unlike the unquoted rule
    # above): shell/file tools legitimately emit working-directory fields
    # (``"pwd": "/home/user"``).
    r"(?i)[\"'](?:api[_-]?key|secret[_-]?(?:access[_-]?)?key"
    r"|(?:access|session)[_-]?token|password|passwd)[\"']\s*:\s*[\"']",
    # AWS secret material by label (STM-origin; forward-synced from
    # memtomem-stm#553). The generic label rule above misses both spellings
    # the AWS toolchain actually emits: ``secret[_-]?key`` needs its two
    # words adjacent (``secret_access_key`` splits them) and
    # ``access[_-]?token`` needs the literal ``access`` (``session_token``
    # has neither). Two alternatives in one rule:
    #
    # - quoted form — ``"SessionToken": "…"`` / ``"SecretAccessKey": "…"``
    #   (STS JSON, python-dict repr, kebab-case serialized headers). The
    #   quote must sit DIRECTLY on both sides of the label and the value
    #   must open as a string, so a JSON-Schema property
    #   (``"session_token": {"type"…`` — object value) and a prefixed key
    #   (``"aws.get_session_token": "unhealthy"``) never fire.
    # - unquoted form — ``AWS_SECRET_ACCESS_KEY=`` / ``aws_session_token =``
    #   (env output, ~/.aws/credentials INI, TOML dotted keys). Carries a
    #   LEFT boundary — token start (``SESSION_TOKEN=``, namespaced
    #   ``TF_VAR_aws_secret_access_key=``) or a directly preceding ``aws``
    #   separator (``aws.secret_access_key =``) — so identifiers that
    #   merely EMBED the label (``get_session_token: unhealthy``,
    #   ``supports_session_token: true``, ``rotateSecretAccessKey: done``)
    #   don't fire. A plain optional ``(?:aws[_-])?`` prefix instead of
    #   the lookbehind pair would drop the namespaced env-var forms, so
    #   don't "simplify" it that way.
    #
    # The AKIA/ASIA rule below catches the key *IDs*; this one catches the
    # *material* those IDs unlock.
    r"(?i)(?:[\"'](?:secret[_-]?access[_-]?key|session[_-]?token)[\"']\s*:\s*[\"']"
    r"|(?:(?<![A-Za-z0-9_.-])|(?<=aws[._-]))"
    r"(?:secret[_-]?access[_-]?key|session[_-]?token)\s*[:=])",
    # The label AWS actually puts on the WIRE for that same session-token
    # material (STM-origin; forward-synced from memtomem-stm#561): botocore
    # DEBUG logs emit the ``x-amz-security-token`` request header verbatim,
    # and every presigned URL generated with temporary credentials carries
    # the ``X-Amz-Security-Token=…`` query parameter — both are routine
    # paste-into-a-note shapes. No rule above reaches either:
    # ``session[_-]?token`` cannot cross the ``security-token`` spelling,
    # and the kebab header shape has no ``aws`` separator directly before
    # the label, so the left-boundary form above misses it too. Two
    # alternatives, mirroring the rule above:
    #
    # - quoted form — ``"x-amz-security-token": "…"`` (serialized header
    #   dicts, JSON or python repr). Quote directly on both sides of the
    #   label and a string-opening value, so an OpenAPI/JSON-Schema header
    #   *definition* (``"X-Amz-Security-Token": {"type"…`` — object value)
    #   never fires.
    # - unquoted form — the raw header line (``x-amz-security-token: FwoG…``)
    #   and the presigned-URL query param. The left boundary rejects only a
    #   directly preceding SEPARATOR (``[_.-]``), not alphanumerics —
    #   narrower than the rule above, on purpose: kebab/dotted compounds
    #   that merely NAME the header (``forward-x-amz-security-token: true``,
    #   ``proxy.headers.x-amz-security-token``) must not fire, but a
    #   bytes-repr wire dump renders the newline before the label as a
    #   LITERAL ``\r\n`` (``send: b'…\r\nx-amz-security-token: FwoG…'`` —
    #   http.client debuglevel), putting ``n`` right before the ``x``, and
    #   that must stay a match. Prose that merely NAMES the header
    #   (``header: x-amz-security-token``) stays negative — the separator
    #   must directly follow the label.
    r"(?i)(?:[\"']x-amz-security-token[\"']\s*:\s*[\"']"
    r"|(?<![_.\-])x-amz-security-token\s*[:=])",
    # Provider-prefixed token formats. Anchored by prefix so false positives
    # on arbitrary high-entropy strings are rare.
    r"(?i)(sk-[a-zA-Z0-9]{20,}|ghp_[a-zA-Z0-9]{36}|xox[bps]-[0-9A-Za-z-]+)",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"(?:(?:sk|pk|rk)_(?:live|test)|whsec)_[A-Za-z0-9]{20,}",
    r"(?<![A-Za-z0-9_])npm_[A-Za-z0-9]{20,}(?![A-Za-z0-9_])",
    r"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])",
    # JWT-ish: three base64url segments separated by dots, anchored to the
    # canonical ``eyJ`` header prefix to limit false positives on arbitrary
    # dotted identifiers. Linear-time form; see ``_JWT_RULE``.
    _JWT_RULE,
    r"(?i)(BEGIN\s+(RSA|EC|OPENSSH|DSA|PGP)\s+PRIVATE\s+KEY)",
    # PKCS#8 private keys, plain and encrypted: the header carries no
    # algorithm label, so the rule above never sees it. This is what OpenSSL 3
    # ``genrsa``/``genpkey`` write by default, and the only PEM form an
    # Ed25519 key has. "begin private key" is ordinary prose where the
    # labelled forms are not, so this rule keeps the dashes and the case. The
    # separators also take backslashes, because a serializer folds a long line
    # at a space: PyYAML writes ``PRIVATE\n  KEY`` in plain style and
    # ``PRIVATE\\\n  \ KEY`` in double-quoted style, its default for non-ASCII
    # text, and both load back to the same key. Public keys and certificates
    # do not match. Out of scope: PuTTY ``.ppk`` (not PEM), the ssh.com
    # ``---- BEGIN SSH2 ENCRYPTED PRIVATE KEY ----`` form, and headers written
    # with escaped dashes (``\u002d``) or in lowercase.
    r"-----BEGIN[\s\\]+(?:ENCRYPTED[\s\\]+)?PRIVATE[\s\\]+KEY-----",
    # --- LTM-origin secret-class additions (issue #1488) -------------------
    # Added at this trust boundary first, ahead of STM, then mirrored back
    # into STM (#1491 / memtomem-stm#549; see module docstring, provenance
    # tier 2). All are case-SENSITIVE on purpose:
    # provider prefixes are fixed-case (``sk-``, ``AIza``, ``glpat-``,
    # ``hf_``, ``gh*_``) — do NOT wrap these under ``(?i)`` or you
    # reintroduce false positives (``AIZA``, ``GLPAT-``). Bounded greedy
    # segments ({20,200}), bounded digit-lookaheads ({0,33}), and exact
    # lengths on the hyphen-inclusive tokens keep ``scan()`` linear-time:
    # a crafted ``sk-proj-``/``glpat-`` repetition cannot drive O(n^2)
    # backtracking (pinned by
    # test_privacy_long_content::test_crafted_repetition_*).
    #
    # Modern OpenAI keys (sk-proj-/sk-svcacct-/sk-admin-): the legacy
    # ``sk-[a-zA-Z0-9]{20,}`` rule above MISSES these — the hyphen after the
    # class word halts the alphanumeric run before {20,}. Anchored on the
    # embedded ``T3BlbkFJ`` marker (base64 of "OpenAI") between two
    # base64url segments → near-zero FP. Segments bounded {20,200}
    # (real-world pre/post-marker segments are 58 or 74 chars). The trailing
    # segment carries a ``(?![A-Za-z0-9_-])`` terminal guard (same class as
    # the Anthropic fix): without it the capped greedy would match the first
    # 200 chars of a longer token-char run. The pre-marker segment needs no
    # guard — the literal ``T3BlbkFJ`` is its terminator.
    r"(?<![A-Za-z0-9_])sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,200}T3BlbkFJ"
    r"[A-Za-z0-9_-]{20,200}(?![A-Za-z0-9_-])",
    # Anthropic keys (sk-ant-apiNN-/adminNN-): also missed by the legacy
    # rule (hyphen after "ant"). Anchored on the exact canonical body —
    # 93 base64url chars + the literal "AA" terminal (a bit-alignment
    # artifact every real key carries; gitleaks + trufflehog both pin it).
    # The exact length + AA terminal is what rejects digit-bearing kebab
    # slugs like "sk-ant-api03-release-notes-2026-migration-guide" (a loose
    # ``{20,}`` body matched those). The terminal guard is
    # ``(?![A-Za-z0-9_-])``, NOT ``\b``: ``-`` is in the body charset, so a
    # bare ``\b`` would treat ``AA-`` as a boundary and let a 93-char kebab
    # slug ending ``...AA-more-doc`` through. The OAuth token
    # (sk-ant-oat01-) has no canonical length and is omitted rather than
    # matched loosely — a follow-up once a stable shape exists (gitleaks
    # issue #2104).
    r"(?<![A-Za-z0-9_])sk-ant-(?:api|admin)\d{2}-[A-Za-z0-9_-]{93}AA(?![A-Za-z0-9_-])",
    # GitHub token family completion: gho_ (OAuth), ghu_ (user-to-server),
    # ghs_ (server-to-server / Actions GITHUB_TOKEN), ghr_ (refresh). Same
    # base62 shape as the already-covered ghp_ (excluded from the class to
    # avoid duplicating it). {36,} min — ghs_ tokens run longer than 40.
    r"(?<![A-Za-z0-9_])gh[ousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])",
    # Google API key (GCP / Firebase / Maps / Gemini): fixed AIza + 35
    # base64url chars (39 total). Trailing negative lookahead pins the exact
    # length so it won't fire on the AIza-prefixed head of a longer blob.
    r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])",
    # GitLab personal access token: unique ``glpat-`` literal + the exact
    # classic 20-char body (gitleaks ``glpat-[\w-]{20}``) with a terminal
    # guard. Exact length is what rejects digit-bearing kebab slugs like
    # "glpat-form-builder-component-name-2026" — a ``{20,}`` superset
    # matched those. Newer 17.x routable tokens (longer body + a
    # ".<checksum>" suffix) are a separate dot-anchored follow-up.
    r"(?<![A-Za-z0-9_])glpat-[0-9A-Za-z_-]{20}(?![0-9A-Za-z_-])",
    # Hugging Face access token (this repo loads HF models). The short
    # ``hf_`` prefix is collision-prone (hf_hub, hf_model), so: exact
    # 34-char alnum body (trufflehog charset — digits matter), both word
    # boundaries, and a digit-in-body lookahead to reject letter-only
    # identifiers.
    r"(?<![A-Za-z0-9_])hf_(?=[A-Za-z0-9]{0,33}[0-9])[A-Za-z0-9]{34}(?![A-Za-z0-9_])",
    # PyPI / TestPyPI upload token (this repo publishes to PyPI). The
    # macaroon header ``AgEIcHlwaS5vcmc`` / ``AgENdGVzdC5weXBpLm9yZw``
    # (base64 of "pypi.org" / "test.pypi.org") is an exact fingerprint →
    # lowest FP of the set.
    r"(?<![A-Za-z0-9_])pypi-Ag(?:EIcHlwaS5vcmc|ENdGVzdC5weXBpLm9yZw)[A-Za-z0-9_-]{50,}",
    # --- LTM-origin additions, GHSA-h6g8-pjgf-2j99 (awaiting the reverse mirror) ---
    # Unlike the label rules above, which fire on the label alone, these need
    # a value: 8+ token characters with a digit (a 20+ run for a bearer token,
    # exactly 40 for an AWS key). Each value is read for at most 256 characters
    # and its digit must fall inside them: an unbounded search re-reads the same
    # run from every label repeated inside it, which is quadratic, and a longer
    # value whose first digit comes later is the accepted miss. (Slack's tokens
    # run on: a match that starts consumes the run greedily with nothing after
    # it that can fail, so that stays linear too.) A value that is a function call (``uuid.uuid4().hex``) is code,
    # not a secret, and is skipped. Whitespace and digits are spelled out
    # (``[ \t\r\n]``, ``[0-9]``) because ``\s`` and ``\d`` mean other sets in the
    # browser's RegExp; ``(?i)`` folds case like the older rules. Measured on a few thousand real notes and docs, that keeps
    # placeholders (``<pw>``, ``${X}``, ``***``, ``changeme``, ``str``) out; a
    # letters-only secret is the accepted miss. Every rule starts only where its
    # leading run starts (the lookbehind), so a long run is entered once.
    #
    # Credentials in a URL's userinfo: ``scheme://[user]:password@``. User and
    # password are printable ASCII without whitespace, string quotes or the URL
    # delimiters (``/?#@``, and ``:`` in the user), so both runtimes count
    # them alike and neighbouring JSON strings do not read as one URL. A
    # password that is a whole placeholder up to the ``@`` (``<pw>``, ``${X}``,
    # ``$X``, ``{{x}}``, ``***``) is left alone; ``$`` or ``*`` inside a real
    # one is not.
    (
        r"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]{0,30}://"
        + _URL_BEFORE_COLON
        + r"{0,256}:"
        + r"(?!(?:<"
        + _URL_AFTER_COLON
        + r"{0,256}>|\$\{"
        + _URL_AFTER_COLON
        + r"{0,256}\}"
        + r"|\$[A-Za-z_][A-Za-z0-9_]{0,256}|\{\{"
        + _URL_AFTER_COLON
        + r"{0,256}\}\}|\*{1,256})@)"
        + r"(?="
        + _URL_AFTER_COLON
        + r"{0,255}[0-9])"
        + _URL_AFTER_COLON
        + r"{8,256}@"
    ),
    # OAuth and API-key labels the older rules do not name, quoted or not.
    r"(?i)(?<![A-Za-z0-9_.-])[\"']?(?:x-api-key|client[_-]?secret|refresh[_-]?token|auth[_-]?token)"
    r"[\"']?[ \t\r\n]*[:=][ \t\r\n]*[\"']?(?![A-Za-z0-9._~+/=-]{0,256}\()"
    r"(?=[A-Za-z0-9._~+/=-]{0,255}[0-9])[A-Za-z0-9._~+/=-]{8,256}",
    # Environment-style assignments: ``GITHUB_TOKEN=…``, ``WEBHOOK_SECRET=…``.
    r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]{0,256}_(?:TOKEN|SECRET)[ \t]*=[ \t]*[\"']?"
    r"(?![A-Za-z0-9._~+/=-]{0,256}\()(?=[A-Za-z0-9._~+/=-]{0,255}[0-9])[A-Za-z0-9._~+/=-]{8,256}",
    # An AWS secret access key written after its label with no ``:`` or ``=``.
    r"(?i)(?<![A-Za-z0-9_.-])aws[_-]?secret[_-]?access[_-]?key[ \t]+"
    r"(?=[A-Za-z0-9/+]{0,39}[0-9])[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])",
    # Slack app-level (``xapp-``) and refresh-capable (``xoxe-``) tokens.
    r"(?<![A-Za-z0-9_])(?:xapp-[0-9]-[A-Za-z0-9-]{10,}|xoxe(?:\.xox[bp])?-[0-9]-[A-Za-z0-9-]{10,})",
    # An opaque bearer token in an Authorization header, quoted or not.
    r"(?i)(?<![A-Za-z0-9_-])[\"']?authorization[\"']?[ \t\r\n]*:[ \t\r\n]*[\"']?bearer[ \t]+"
    r"(?![A-Za-z0-9._~+/=-]{0,256}\()(?=[A-Za-z0-9._~+/=-]{0,255}[0-9])[A-Za-z0-9._~+/=-]{20,256}",
)

#: Indexes of the rules that read a value for at most 256 characters, so a hit
#: may stop inside a longer token. A consumer that masks hit spans (session
#: tracing) extends these over the rest of the token run.
BOUNDED_VALUE_RULES: frozenset[int] = frozenset(
    i for i, p in enumerate(DEFAULT_PATTERNS) if p.endswith("{8,256}") or p.endswith("{20,256}")
)


# ---------------------------------------------------------------------------
# JS-RegExp translation
# ---------------------------------------------------------------------------
#
# The Web UI's compose-mode privacy warning needs to scan textarea content
# client-side using the same patterns the server enforces. Python's ``re``
# and JavaScript's ``RegExp`` diverge on inline flag groups: ``(?i)foo``
# parses in Python but raises ``SyntaxError: Invalid group`` in JS. The
# translator below lifts a position-0 inline flag group into JS-style
# global flags and hard-rejects any construct it can't safely translate,
# so a silent semantic divergence cannot reach the client.

_LEADING_INLINE_FLAGS_RE = re.compile(r"^\(\?([imsux]+)\)")
_INLINE_FLAG_GROUP_RE = re.compile(r"\(\?[imsux]+\)")
_NAMED_GROUP_RE = re.compile(r"\(\?P<")
_INLINE_COMMENT_RE = re.compile(r"\(\?#")
_FLAG_NEGATION_RE = re.compile(r"\(\?[imsux]*-[imsux]+[:)]")


def _has_unescaped_python_anchor(pat: str) -> bool:
    r"""True iff ``pat`` contains an unescaped ``\A`` or ``\Z`` anchor.

    A run of consecutive backslashes immediately before ``A`` or ``Z`` is
    "active" (the final ``\`` escapes the next char) iff its length is odd.
    Even-length runs are all ``\\`` literal-backslash pairs and leave the
    next char unescaped — so ``r"foo\\Abar"`` (run of 2) is literal text
    ``foo\Abar`` with no anchor, while ``r"foo\\\Abar"`` (run of 3) is a
    literal ``\`` followed by the real ``\A`` anchor.

    Character-class context (e.g. ``[\A]``) is intentionally out of scope
    (issue #594): this helper checks top-level escape state only. Python's
    ``re`` rejects ``[\A]`` at compile time anyway, and a secret-class
    regex putting ``\A`` inside ``[…]`` is implausible.
    """
    i, n = 0, len(pat)
    while i < n:
        if pat[i] != "\\":
            i += 1
            continue
        j = i
        while j < n and pat[j] == "\\":
            j += 1
        if (j - i) % 2 == 1 and j < n and pat[j] in ("A", "Z"):
            return True
        i = j
    return False


def _has_possessive_quantifier(pat: str) -> bool:
    """True iff ``pat`` has a possessive quantifier (``*+``, ``{m,n}+``, …) or an
    atomic group ``(?>…)``. JS has neither.

    Read off the tree ``re`` itself parses, not the pattern text: whether a
    ``+`` makes a quantifier possessive depends on escapes, character classes
    and which braces count, and a hand-written scan of that grammar kept
    getting cases wrong. A pattern ``re`` cannot parse is left to the compile
    check at the end of ``to_js_pattern``.
    """
    try:
        tree = _re_parser.parse(pat)
    except re.error:
        return False
    # An explicit stack, so nesting that ``re`` accepts cannot exhaust ours.
    stack: list[object] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, _re_parser.SubPattern):
            for op, av in node:
                if op in (POSSESSIVE_REPEAT, ATOMIC_GROUP):
                    return True
                stack.append(av)
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return False


# Map Python inline flag chars to ``re`` module flags so the translated
# body can be sanity-compiled. ``x`` (verbose) is intentionally absent —
# verbose mode strips whitespace + ``#`` comments and has no JS equivalent,
# so it's hard-rejected upstream.
_PY_FLAG_TO_RE = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
    "u": re.UNICODE,
}


def flags_str_to_re_flags(flags: str) -> int:
    out = 0
    for ch in flags:
        out |= _PY_FLAG_TO_RE.get(ch, 0)
    return out


def to_js_pattern(pat: str) -> tuple[str, str]:
    """Translate a Python regex string to a JS-RegExp ``(body, flags)`` pair.

    Translates only what ``DEFAULT_PATTERNS`` actually uses today: a
    position-0 inline flag group like ``(?i)foo`` or ``(?ims)foo`` is
    lifted into a flags string and stripped from the body. Everything
    else passes through unchanged.

    Hard-rejects (raises ``ValueError``) any construct whose JS semantics
    differ or don't exist:

    - **Mid-pattern inline flag groups** (anywhere except position 0).
      In Python, ``foo(?i)bar`` makes ``bar`` case-insensitive while
      ``foo`` stays sensitive — JS has no per-segment flag scope, so a
      naive lift would silently change semantics.
    - **Verbose mode** (``(?x)`` or any leading group containing ``x``).
      Verbose mode strips whitespace + ``#`` comments before matching,
      which the translator does not do.
    - **Inline flag negation** like ``(?-i)`` or ``(?i-m:...)`` —
      same per-segment-scope problem as mid-pattern lifts.
    - **Named groups** ``(?P<name>...)`` — JS uses ``(?<name>...)`` and
      a rewrite is not implemented (none of the current patterns use
      named groups).
    - **Inline comments** ``(?#comment)`` — no JS equivalent.
    - **Python-only anchors** ``\\A`` and ``\\Z`` — use ``^`` / ``$``
      with the ``m`` flag in JS instead.
    - **Possessive quantifiers** like ``*+`` and **atomic groups** ``(?>…)``
      — JS has neither. A pattern that needs one for linear time gets a JS
      copy in ``_JS_PATTERN_OVERRIDES``.

    Returns ``(body, flags)`` where ``flags`` is a (possibly empty) string
    of distinct chars from ``imsu``. The caller is responsible for
    feeding this into ``new RegExp(body, flags)``.

    Note on fail-loud-at-import: ``JS_PATTERNS`` below calls this for
    every entry in ``DEFAULT_PATTERNS`` at module import. Adding a
    pattern that this translator can't handle will break
    ``from memtomem import privacy`` — and therefore ``mm web`` startup,
    every test that imports privacy, and every MCP ``mem_add`` call.
    This is **intentional**: a silent client-warning bypass would be
    worse than a loud failure that forces the contributor to either
    translate the construct or accept the breakage. If you hit this
    while adding a pattern, extend ``to_js_pattern`` rather than
    suppressing the error.
    """
    if _has_unescaped_python_anchor(pat):
        raise ValueError(
            f"Pattern {pat!r} uses Python-only construct: \\A or \\Z anchor "
            "(JS has no equivalent — use ^ / $ with the m flag)"
        )
    if _NAMED_GROUP_RE.search(pat):
        raise ValueError(
            f"Pattern {pat!r} uses Python-only construct: named group (?P<...>) "
            "(JS uses (?<...>); rewrite not implemented)"
        )
    if _INLINE_COMMENT_RE.search(pat):
        raise ValueError(f"Pattern {pat!r} uses Python-only construct: inline comment (?#...)")
    if _FLAG_NEGATION_RE.search(pat):
        raise ValueError(
            f"Pattern {pat!r} uses Python-only construct: inline flag negation "
            "(JS has no per-segment flag scope)"
        )
    if _has_possessive_quantifier(pat):
        raise ValueError(
            f"Pattern {pat!r} uses Python-only construct: possessive quantifier "
            "or atomic group (JS has neither; add a JS copy to _JS_PATTERN_OVERRIDES)"
        )

    body = pat
    flags = ""
    leading = _LEADING_INLINE_FLAGS_RE.match(pat)
    if leading:
        flag_chars = leading.group(1)
        if "x" in flag_chars:
            raise ValueError(
                f"Pattern {pat!r} uses Python-only construct: verbose mode (?x) "
                "(verbose mode strips whitespace and #-comments — JS has no equivalent)"
            )
        flags = "".join(sorted(set(flag_chars)))
        body = pat[leading.end() :]

    # Anything that still looks like an inline flag group is mid-pattern.
    # JS ``RegExp`` flags are global to the regex; lifting a mid-pattern
    # ``(?i)`` to a global flag would change semantics (the unflagged
    # prefix would also become case-insensitive).
    if _INLINE_FLAG_GROUP_RE.search(body):
        raise ValueError(
            f"Pattern {pat!r} uses Python-only construct: mid-pattern inline flag group "
            "(JS RegExp has no per-segment flag scope)"
        )

    # Sanity check: the translated body + lifted flags must still parse
    # as a valid Python regex. This is the translator's own contract,
    # not a JS-runtime check.
    try:
        re.compile(body, flags_str_to_re_flags(flags))
    except re.error as exc:  # pragma: no cover — defensive; current patterns all parse
        raise ValueError(
            f"Pattern {pat!r} translation produced invalid regex {body!r}: {exc}"
        ) from exc

    return body, flags


# The browser's copy of a pattern whose server form ``to_js_pattern`` rejects.
# The JWT rule's linear form needs possessive quantifiers; the browser gets
# ``_JWT_RULE_JS``, the same rule written without them (see its comment).
_JS_PATTERN_OVERRIDES: dict[str, str] = {_JWT_RULE: _JWT_RULE_JS}

# Pre-computed JS-shape view of ``DEFAULT_PATTERNS`` and a stable hash over
# it. Both are computed once at import (the pattern tuple is immutable).
JS_PATTERNS: tuple[dict[str, str], ...] = tuple(
    {"pattern": body, "flags": flags}
    for body, flags in (to_js_pattern(_JS_PATTERN_OVERRIDES.get(p, p)) for p in DEFAULT_PATTERNS)
)
JS_PATTERNS_SHA: str = hashlib.sha256(
    json.dumps(JS_PATTERNS, sort_keys=True, separators=(",", ":")).encode("utf-8")
).hexdigest()


# Outcome labels recorded for every gated content scan.
#   blocked                  — at least one hit; ``force_unsafe`` not set; write rejected.
#   pass                     — no hits; write proceeded.
#   bypassed                 — at least one hit; ``force_unsafe=True``; write proceeded.
#   blocked_project_shared   — ``force_unsafe=True`` attempted on a write
#                               whose resolved scope is ``project_shared``.
#                               Hard refusal: the bypass valve does NOT
#                               apply to git-tracked tiers because git
#                               history retracts to no clone, ever.
#                               LTM-only outcome — does NOT auto-sync to
#                               STM (STM has no scope axis); see module
#                               docstring "Sync rule (asymmetric)".
# The four-label split is the audit surface: "blocked" measures guard
# value on user-tier writes, "bypassed" measures escape-hatch usage,
# "blocked_project_shared" measures attempted bypass into git history.
_VALID_OUTCOMES: tuple[str, ...] = (
    "blocked",
    "pass",
    "bypassed",
    "blocked_project_shared",
    # A file that declared ``redaction: documents-patterns`` in its
    # frontmatter and whose every hit is an exemptible label rule
    # (issue #2076, ADR-0006 Axis E.5). Distinct from "bypassed": the
    # declaration is per-file, visible in the file, and narrower — it
    # waives only ``EXEMPTIBLE_DOC_PATTERNS``, never a token/PEM/AWS hit.
    "exempted",
)


@dataclass(frozen=True)
class RedactionHit:
    """A single matched span.

    Original matched bytes are intentionally not retained — error messages
    and audit records must never echo secret content back to the caller.
    """

    pattern_index: int
    span: tuple[int, int]


# ADR-0006 Axis E.5 / issue #2076 — the only patterns a per-file
# ``redaction: documents-patterns`` declaration may waive.
#
# Keyed by the literal regex **string**, not by index: ``DEFAULT_PATTERNS`` is
# synced from memtomem-stm and a resync may reorder it, which would silently
# re-point index-based entries at unrelated rules. ``test_privacy`` pins both
# membership and the count.
#
# Deliberately only the two broad *unquoted* label rules — the ones that fire
# on ordinary prose writing ``api_key=`` or ``password:``. The quoted-JSON
# label rule is NOT here: it exists for genuinely serialized credentials
# (``docker inspect`` / ``kubectl get secret -o json`` / DB config), where an
# arbitrary password matches no provider-token pattern, so nothing else in the
# set would catch it.
#: The two rules by value, so a reordering STM sync cannot re-point the
#: allowlist at whatever moved into slots 0 and 1 — which is exactly what
#: ``DEFAULT_PATTERNS[0], DEFAULT_PATTERNS[1]`` would have done, silently, and
#: a membership-plus-count test would still have passed. ``test_privacy``
#: asserts exact equality against these literals *and* their presence in
#: ``DEFAULT_PATTERNS``, so a sync that edits either rule fails loudly here
#: rather than widening or emptying the allowlist.
_LABEL_RULE_UNQUOTED_KEYS = r"(?i)(api[_-]?key|secret[_-]?key|access[_-]?token)\s*[:=]"
# B105 (hardcoded password) keys off the *name*; this is the detection
# pattern, not a credential. Suppressed inline below.
_LABEL_RULE_UNQUOTED_PASSWORD = r"(?i)(password|passwd|pwd)\s*[:=]"  # nosec B105

EXEMPTIBLE_DOC_PATTERNS: tuple[str, ...] = (
    _LABEL_RULE_UNQUOTED_KEYS,
    _LABEL_RULE_UNQUOTED_PASSWORD,
)

#: The quoted-JSON twin of the two rules above, by value for the same reason.
_LABEL_RULE_QUOTED_JSON = (
    r"(?i)[\"'](?:api[_-]?key|secret[_-]?(?:access[_-]?)?key"
    r"|(?:access|session)[_-]?token|password|passwd)[\"']\s*:\s*[\"']"
)

#: The label rules whose *value* the index-only projection
#: (``memtomem.indexing.privacy_projection``) is allowed to adjudicate: the
#: label names a bounded value the projection can replace with a marker. Every
#: other rule — provider tokens, PEM material, AWS key IDs — matches the secret
#: itself, so there is no separable value to mask and the file must block.
#:
#: Keyed by literal regex string, never by index, for the reason spelled out
#: above ``EXEMPTIBLE_DOC_PATTERNS``: a resync from memtomem-stm may reorder
#: ``DEFAULT_PATTERNS``, and an ordinal would then silently re-point the
#: projection at whatever moved into that slot — a provider-token hit would
#: become "maskable" and its file would index instead of blocking.
PROJECTABLE_LABEL_PATTERNS: tuple[str, ...] = (
    _LABEL_RULE_UNQUOTED_KEYS,
    _LABEL_RULE_UNQUOTED_PASSWORD,
    _LABEL_RULE_QUOTED_JSON,
)

#: Subset of the above whose match ends *on the opening quote of the value*
#: rather than on the ``:``/``=`` separator, so the value span starts inside a
#: quoted string. The projection needs this distinction to find the value end.
QUOTED_LABEL_PATTERNS: tuple[str, ...] = (_LABEL_RULE_QUOTED_JSON,)


def exemption_covers(hits: list[RedactionHit]) -> bool:
    """True when a declared exemption may waive **every** hit in ``hits``.

    All-or-nothing on purpose: a note documenting ``api_key=`` that also
    carries a real ``sk-...`` token (or a quoted-JSON credential) stays
    blocked. Mixed content is exactly the case where a standing per-file
    exemption would otherwise become a silent ingest path for a secret
    pasted into the file long after the declaration was written.

    An empty hit list is not an exemption case (the guard returns ``pass``
    before consulting this) and answers ``False``.
    """
    if not hits:
        return False
    exemptible = {
        DEFAULT_PATTERNS.index(p) for p in EXEMPTIBLE_DOC_PATTERNS if p in DEFAULT_PATTERNS
    }
    if not exemptible:
        # Redundant by construction — ``hits`` is non-empty, so an empty
        # comparison set already makes the ``all(...)`` below false. Kept
        # explicit because "what happens if a sync empties the allowlist" is
        # the first question a reader of a security gate asks, and an answer
        # that depends on reading the next line is a worse answer.
        return False
    return all(h.pattern_index in exemptible for h in hits)


@lru_cache(maxsize=1)
def _compile(patterns: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for p in patterns:
        try:
            compiled.append(re.compile(p))
        except re.error as exc:
            logger.warning("Invalid privacy pattern %r: %s", p, exc)
    return tuple(compiled)


def scan(text: str, patterns: tuple[str, ...] | None = None) -> list[RedactionHit]:
    """Return all redaction hits in ``text``.

    Scans the entire string. An earlier revision capped at the first 10 K
    chars to mirror STM's compression-side scanner, but at the LTM trust
    boundary that cap is a silent bypass: a secret pasted past the 10 K
    mark wrote through unredacted. The asymmetry with STM is intentional
    and one-directional — STM's window is a compression-routing signal
    (does this block contain anything sensitive enough to skip), while
    the LTM scan is a write-rejection gate. The two contracts diverge,
    and the trust boundary lives here.

    All current ``DEFAULT_PATTERNS`` are simple short regexes (provider
    tokens, PEM headers, etc.); ``re.finditer`` runs in linear time and
    a 1 MB input stays comfortably under the perf ceiling pinned by
    ``test_privacy_long_content``. A future quadratic regression in the
    pattern set or scan implementation fails that test loudly.
    """
    effective = patterns if patterns is not None else DEFAULT_PATTERNS
    if not effective:
        return []
    compiled = _compile(tuple(effective))
    hits: list[RedactionHit] = []
    for idx, pat in enumerate(compiled):
        restore_start = pat.pattern == _JWT_RULE
        floor = 0
        for m in pat.finditer(text):
            start = _jwt_old_start(text, m.start(), floor) if restore_start else m.start()
            hits.append(RedactionHit(pattern_index=idx, span=(start, m.end())))
            floor = m.end()
    return hits


_JWT_SEGMENT_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_]")


def value_scan_parts(value: object) -> list[str]:
    """Every dict key and string inside a JSON value, raw, in a fixed order.

    A guard that scans only ``json.dumps(value)`` sees each string with
    ``"`` as ``\\"`` and a newline as ``\\n``, so a rule that needs a literal
    quote or whitespace misses a secret the store will persist and return
    verbatim. Scan these parts alongside the serialized form, which still
    carries the key/value pairing the quoted-label rule matches.

    ``value`` is the decoded form that is persisted (``json.loads`` of the
    serialized value). Order: a dict's keys in sorted order, each followed by
    its value; a list's items in order. Join the parts with a non-whitespace
    separator so a label in one part cannot pair with the next one.
    """
    parts: list[str] = []
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            parts.append(node)
        elif isinstance(node, dict):
            for key in sorted(node, key=str, reverse=True):
                stack.append(node[key])
                stack.append(key)
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return parts


_HEX = "[0-9a-fA-F]"
# One escape sequence, matched left to right so ``\\n`` reads as an escaped
# backslash followed by ``n``. A high+low surrogate pair is tried before a
# single ``\uXXXX`` so the pair becomes one character.
_ESCAPE_RE = re.compile(
    rf"\\(?:u([dD][89abAB]{_HEX}{{2}})\\u([dD][c-fC-F]{_HEX}{{2}})"
    rf"|u({_HEX}{{4}})"
    r'|(["\\/bfnrt]))'
)
_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_ESCAPE_PASSES = 2
VIEW_SEPARATOR = "\n---\n"


def _resolve_escape(match: re.Match[str]) -> str:
    high, low, single, simple = match.groups()
    if simple is not None:
        return _SIMPLE_ESCAPES[simple]
    if high is not None:
        code = 0x10000 + ((int(high, 16) - 0xD800) << 10) + (int(low, 16) - 0xDC00)
        return chr(code)
    code = int(single, 16)
    # A lone surrogate cannot be encoded; leave it spelled out.
    return match.group(0) if 0xD800 <= code <= 0xDFFF else chr(code)


def escape_views(text: str) -> list[str]:
    """``text``, then up to two copies with JSON-style escape sequences resolved.

    A JSON file, a JSON string inside a header or a shell command inside a
    JSON string spells ``"`` as ``\\"``, a newline as ``\\n`` and any
    character as ``\\uXXXX``. Rules that need a literal quote or whitespace
    (the quoted-label rule, a PEM header split across lines) miss that
    spelling, while whoever reads the file decodes it. Each view resolves
    one level of ``\\"``, ``\\\\``, ``\\/``, ``\\b``, ``\\f``, ``\\n``,
    ``\\r``, ``\\t`` and ``\\uXXXX``; a lone surrogate stays escaped and
    any other ``\\X`` is left as is. A view keeps the text's structure, so a
    key and its value stay side by side; nothing is parsed.

    The views exist only to be scanned. Join them with
    :data:`VIEW_SEPARATOR`, which is not whitespace, so a match cannot run
    from the end of one view into the next.
    """
    views = [text]
    current = text
    for _ in range(_ESCAPE_PASSES):
        if "\\" not in current:
            break
        resolved = _ESCAPE_RE.sub(_resolve_escape, current)
        if resolved == current:
            break
        views.append(resolved)
        current = resolved
    return views


def scan_with_escape_views(text: str) -> list[RedactionHit]:
    """:func:`scan` over ``text`` and its :func:`escape_views`.

    A hit's span is an offset into ``VIEW_SEPARATOR.join(escape_views(text))``:
    one at or past ``len(text)`` lies in a view, not in ``text``. The same
    secret can be counted once per view it appears in.
    """
    return scan(VIEW_SEPARATOR.join(escape_views(text)))


def _jwt_old_start(text: str, start: int, floor: int) -> int:
    """Where ``_JWT_RULE_OLD`` began the match ``_JWT_RULE`` began at ``start``.

    Both rules end the match at the same place, but the new one may begin at
    a later ``eyJ`` in the same run of segment characters. The old one began
    at the run's first ``eyJ`` that sits on an ASCII word boundary, since everything
    from there to ``start`` is segment characters. Redaction masks from the
    start and the audit commands report it, so callers get the old one.
    ``floor`` is the previous match's end: neither rule overlaps matches, and
    stopping there keeps the total walk linear.
    """
    run = start
    while run > floor and text[run - 1] in _JWT_SEGMENT_CHARS:
        run -= 1
    i = text.find("eyJ", run, start)
    while i != -1:
        if i == 0 or not _WORD_CHAR_RE.match(text[i - 1]):
            return i
        i = text.find("eyJ", i + 1, start)
    return start


def has_emit_risk(text: str) -> bool:
    """True if ``text`` would leak a secret or a filesystem path when emitted.

    The shared core of the report emit-boundary: a string is unsafe to echo
    into a report/verdict/log when it carries a path separator (``/`` or ``\\``,
    the absolute-path shape) or matches a secret pattern. Callers layer their
    own extra restrictions on top (e.g. the gate's reason sanitizer also bars
    control characters and caps length); the secret + path check lives here so
    the replay report and the quality gate cannot drift apart.
    """
    return "/" in text or "\\" in text or bool(scan(text))


_lock = Lock()
_outcomes: dict[str, int] = {o: 0 for o in _VALID_OUTCOMES}
_by_tool: dict[str, dict[str, int]] = defaultdict(lambda: {o: 0 for o in _VALID_OUTCOMES})


def record(outcome: str, tool: str) -> None:
    """Increment the outcome counter for ``tool``.

    ``outcome`` must be one of ``_VALID_OUTCOMES``. Unknown values are
    dropped with a warning so adding a new outcome name without updating
    the validator surfaces loudly rather than silently.
    """
    if outcome not in _VALID_OUTCOMES:
        logger.warning("privacy.record: unknown outcome %r (tool=%r); skipped", outcome, tool)
        return
    with _lock:
        _outcomes[outcome] += 1
        _by_tool[tool][outcome] += 1


class PrivacySnapshot(TypedDict):
    outcomes: dict[str, int]
    by_tool: dict[str, dict[str, int]]


def snapshot() -> PrivacySnapshot:
    """Return a deep-copied counter snapshot.

    Safe to mutate or serialise without affecting the live counters.
    """
    with _lock:
        return {
            "outcomes": dict(_outcomes),
            "by_tool": {tool: dict(counts) for tool, counts in _by_tool.items()},
        }


def reset_for_tests() -> None:
    """Zero all counters. Production code does not call this."""
    with _lock:
        for o in _VALID_OUTCOMES:
            _outcomes[o] = 0
        _by_tool.clear()


@dataclass(frozen=True)
class WriteGuardResult:
    """Outcome of a single ``enforce_write_guard`` call.

    ``decision`` is one of ``_VALID_OUTCOMES``. ``hits`` is the raw
    :func:`scan_with_escape_views` result so callers can size-quote it in
    user-facing errors (length only, never the matched bytes). Spans are
    offsets into the content joined with its escape views, so a span at or
    past the content's length points into a view, and one secret can be
    counted once per view.
    """

    decision: str
    hits: list[RedactionHit]


_AUDIT_VALUE_MAX_LEN = 200
_AUDIT_REDACTED_MARKER = "<redacted: secret-shape>"


def sanitize_audit_value(value: object) -> object:
    """Strip secret-shaped substrings from a single audit-context value.

    The helper's audit log emits ``audit_context`` after ``surface=`` so
    operators can correlate a bypass with the request shape (path, key,
    namespace, etc). Several callers pass user-controllable strings —
    file paths, upload filenames, scratch keys — and a bypass that
    happens to embed the same secret in those fields would otherwise
    leak it through the log line.

    Non-string values (``None``, ``int``, ``bool``) pass through. Strings
    are re-scanned the way the guard scans content, escape views included;
    any hit replaces the value entirely with a fixed marker, and very
    long strings are truncated so a multi-megabyte path can't blow up
    the audit line either.
    """
    if not isinstance(value, str):
        return value
    if scan_with_escape_views(value):
        return _AUDIT_REDACTED_MARKER
    if len(value) > _AUDIT_VALUE_MAX_LEN:
        return value[:_AUDIT_VALUE_MAX_LEN] + "...(truncated)"
    return value


#: Pre-#2076 name. The helper became public when the indexer's exemption
#: parser (``indexing/redaction_exemption.py``) needed it from outside this
#: module; the alias keeps older references working.
_sanitize_audit_value = sanitize_audit_value


def emit_bypass_audit(
    *,
    surface: str,
    content_chars: int,
    hits: int,
    audit_context: dict[str, object] | None = None,
) -> None:
    """Emit a structured ``redaction bypass`` warning with sanitized context.

    Public seam for callers that pre-scan their own content and cannot
    route through :func:`enforce_write_guard` — currently
    ``mem_batch_add``'s transactional path, which decides per-item
    bypass after a whole-batch hit-collection pass and therefore
    can't take :class:`WriteGuardResult` 's single-content shape.
    Funnelling that callsite through this helper instead of an ad-hoc
    ``logger.warning`` keeps the "matched bytes never reach logs"
    invariant in one place: every audit value passes through
    :func:`sanitize_audit_value` first.

    The corresponding counter (:func:`record`) is intentionally **not**
    bumped here — callers that have their own per-item bookkeeping
    (again, ``mem_batch_add``) own the counter contract and would
    double-count if this helper also recorded.
    """
    if audit_context:
        sanitized = {k: sanitize_audit_value(v) for k, v in audit_context.items()}
        ctx_pairs = ", " + ", ".join(f"{k}={v!r}" for k, v in sanitized.items())
    else:
        ctx_pairs = ""
    logger.warning(
        "redaction bypass via force_unsafe=True (surface=%s%s, content_chars=%d, hits=%d)",
        surface,
        ctx_pairs,
        content_chars,
        hits,
    )


DECLARED_EXEMPTION_DOCUMENTS_PATTERNS = "documents-patterns"


def emit_exemption_audit(
    *,
    surface: str,
    decision: str,
    content_chars: int,
    hits: int,
    audit_context: dict[str, object] | None = None,
) -> None:
    """Emit a structured audit line for a file-declared redaction exemption.

    Separate from :func:`emit_bypass_audit`, whose message hard-codes
    ``force_unsafe=True`` — reusing it for a declaration would report a
    mechanism the caller never used. The line always names the **actual**
    decision, so a refused declaration (``project_shared``, or hits outside
    :data:`EXEMPTIBLE_DOC_PATTERNS`) is as visible as an honoured one.

    Every context value goes through :func:`sanitize_audit_value` first:
    matched bytes never reach error messages, audit lines, or responses.
    """
    if audit_context:
        sanitized = {k: sanitize_audit_value(v) for k, v in audit_context.items()}
        ctx_pairs = ", " + ", ".join(f"{k}={v!r}" for k, v in sanitized.items())
    else:
        ctx_pairs = ""
    logger.warning(
        "redaction exemption declared in file (surface=%s, decision=%s%s, "
        "content_chars=%d, hits=%d)",
        surface,
        decision,
        ctx_pairs,
        content_chars,
        hits,
    )


#: How a caller established the ``project_shared`` consent that
#: :func:`emit_project_shared_confirmation` records.
#:
#: ``flag``     — a CLI flag was passed: ``--confirm-project-shared``. A surface
#:                that ever accepts another spelling names it in
#:                ``audit_context`` as ``flag='--…'`` rather than adding a
#:                mechanism value; none does now (``mm context pull``'s
#:                ``--yes`` was the last, refused since 0.7.0, #2318).
#: ``prompt``   — a CLI interactive confirm was answered yes.
#: ``param``    — an MCP tool kwarg / library kwarg ``confirm_project_shared=True``.
#: ``request``  — a web request body/query field said true.
CONSENT_MECHANISMS: frozenset[str] = frozenset({"flag", "prompt", "param", "request"})


def emit_project_shared_confirmation(
    *,
    surface: str,
    mechanism: str,
    action: str = "write",
    audit_context: dict[str, object] | None = None,
) -> None:
    """Emit the ADR-0011 §5 Gate B consent audit line.

    ADR-0011 §5 pairs two gates on every ``project_shared`` mutation: Gate A
    refuses a bypass at the content chokepoint (counted as
    ``blocked_project_shared``, audited by :func:`emit_bypass_audit`), and
    Gate B requires an explicit confirmation at the surface. Only the refusal
    half was observable until #2306 — a reviewer could see attempted bypasses
    into git history but never a consented write, so a bug in flag handling
    left no trace. This is the success half: every surface that gates on
    ``confirm_project_shared`` calls it once the consent is established.

    **Records the consent, not the write.** Gate A, a host-write gate, a lock
    timeout, or a collision can still refuse *after* this line is emitted. It
    says a human (or an agent acting for one) authorised a git-tracked write
    at ``surface``, which is the thing that has no other record. A dry run
    writes nothing and so emits nothing — which is a statement about what
    is *recorded*, not about what is *asked*: a surface may still require the
    confirmation on a preview call, its own contract and not something this
    line reports on.

    **Log line only, no counter.** :data:`_VALID_OUTCOMES` labels the outcome
    of a *content scan*; a consent is not a scan, and folding it into those
    counters would break the "one outcome per scanned write" reading that
    ``mem_add_redaction_stats`` and Settings → Redaction present. Like
    ``blocked_project_shared``, this is LTM-only and does not sync to STM
    (STM has no scope axis) — see the module docstring's "Sync rule".

    ``mechanism`` must be one of :data:`CONSENT_MECHANISMS`; an unknown value
    raises rather than logging, because every caller is first-party and a
    typo would otherwise ship a line no operator query matches.

    Every context value goes through :func:`sanitize_audit_value` first:
    matched bytes never reach error messages, audit lines, or responses.
    Callers pass identifying scalars (artifact kind/name, namespace, chunk
    id, counts) and deliberately not absolute paths — this line fires on a
    routine, successful action, so its context stays narrower than a
    bypass's.
    """
    if mechanism not in CONSENT_MECHANISMS:
        raise ValueError(
            f"unknown consent mechanism {mechanism!r}; expected one of {sorted(CONSENT_MECHANISMS)}"
        )
    if audit_context:
        sanitized = {k: sanitize_audit_value(v) for k, v in audit_context.items()}
        ctx_pairs = ", " + ", ".join(f"{k}={v!r}" for k, v in sanitized.items())
    else:
        ctx_pairs = ""
    logger.warning(
        "project_shared consent recorded (project_shared.confirmed_via=%s, "
        "mechanism=%s, action=%s%s)",
        sanitize_audit_value(surface),
        mechanism,
        sanitize_audit_value(action),
        ctx_pairs,
    )


def _record_outcome(outcome: str, tool: str) -> None:
    record(outcome, tool)


def enforce_write_guard(
    content: str,
    *,
    surface: str,
    force_unsafe: bool = False,
    scope: str = "user",
    declared_exemption: str | None = None,
    audit_context: dict[str, object] | None = None,
    record_outcome: bool = True,
    count_outcome: bool = True,
) -> WriteGuardResult:
    """Trust-boundary content scan + counter increment + audit log.

    Centralises the redaction guard so every ingress surface (MCP
    ``mem_add`` / ``mem_edit``, Web ``POST /api/add`` / ``POST /upload``
    / ``PATCH /chunks/{id}`` / scratch promote, CLI ``mm add`` / shell
    ``add`` / agent share, and the LangGraph integration) shares one
    scan-decide-log shape. ``surface`` is the audit identifier passed
    to ``record()``.

    On a hit:

    - ``force_unsafe=True`` records ``"bypassed"`` and emits a
      structured audit log line. Extra request shape (namespace, file,
      route, item_idx, …) is rendered from ``audit_context`` as
      ``key=value`` pairs **after** the ``surface=`` field. Each
      audit value is run through ``sanitize_audit_value`` first so a
      secret embedded in a user-controlled string field (path,
      filename, key) cannot leak through the bypass log either —
      matched bytes never reach error messages, audit lines, or
      response bodies.
    - ``force_unsafe=False`` records ``"blocked"`` and returns a
      result whose ``decision == "blocked"``. The caller picks the
      user-facing error message (HTTP 403 / CLI exception / MCP error
      string) so each surface keeps its native error shape.

    Scope-aware refusal (ADR-0011 §5 Gate A):

    - When ``scope == "project_shared"`` and ``force_unsafe=True``,
      the bypass valve is hard-refused: the call records
      ``"blocked_project_shared"`` and returns a result whose
      ``decision == "blocked_project_shared"``. The audit log is
      still emitted (so SOC pipelines can alert on the attempt) but
      the write does NOT proceed. Rationale: ``project_shared``
      content goes into git history; even an instant ``git rm``
      cannot retract it from any clone or reflog, so the trust
      boundary moves from the user's machine to every clone of the
      repo forever. The user-facing path to write a force-unsafe
      memory is ``scope="project_local"`` (gitignored) or
      ``scope="user"`` (private to the user).

    Per-file declared exemption (ADR-0006 Axis E.5, issue #2076):

    - ``declared_exemption="documents-patterns"`` is set by the indexer
      when the file on disk declares that key in its frontmatter. It
      records ``"exempted"`` and returns ``decision == "exempted"``
      **only** when every hit belongs to :data:`EXEMPTIBLE_DOC_PATTERNS`
      (the two broad unquoted label rules); any other hit — provider
      token, PEM block, AWS material, quoted-JSON credential — falls
      through to ``"blocked"`` with ``exemption_refused`` in the audit
      line. Both outcomes are audit-logged via
      :func:`emit_exemption_audit`.
    - ``force_unsafe`` wins when both are set: it is the invocation-scoped
      valve the caller asked for explicitly, and its audit line is the one
      that describes what happened.
    - ``scope == "project_shared"`` hard-refuses the declaration exactly as
      it hard-refuses ``force_unsafe`` (ADR-0011 §5).
    - Only surfaces that adjudicate a **file** pass this: ingress guards
      scanning request content (``mem_add`` / ``mem_edit`` / upload / chunk
      edit) do not, and keep refusing.

    Transactional callers (``mem_batch_add``) pass
    ``record_outcome=False`` so the per-entry decisions can be
    collected without committing counters; the caller then runs
    :func:`record` once it has decided whether to commit the whole
    batch. This preserves the "no pass record on rejected batch"
    invariant the batch path relies on for clean audit semantics.

    ``count_outcome=False`` drops only the counter increment and keeps every
    audit line. The indexer passes it when the write it is indexing was already
    counted at its own ingress, so one write is not counted twice while the
    whole-file bypass and exemption lines still reach the log.
    """

    def record(outcome: str, tool: str) -> None:
        if count_outcome:
            _record_outcome(outcome, tool)

    hits = scan_with_escape_views(content)
    if not hits:
        if record_outcome:
            record("pass", surface)
        return WriteGuardResult("pass", [])
    declared = declared_exemption == DECLARED_EXEMPTION_DOCUMENTS_PATTERNS
    if (force_unsafe or declared) and scope == "project_shared":
        if record_outcome:
            record("blocked_project_shared", surface)
            ctx = {**(audit_context or {}), "blocked_scope": "project_shared"}
            if declared and not force_unsafe:
                # Name the mechanism that was actually refused. ADR-0011 §5:
                # the ceiling is the same for both valves — project_shared
                # content reaches git history, where nothing can retract it.
                emit_exemption_audit(
                    surface=surface,
                    decision="blocked_project_shared",
                    content_chars=len(content),
                    hits=len(hits),
                    audit_context={**ctx, "exemption": declared_exemption},
                )
            else:
                emit_bypass_audit(
                    surface=surface,
                    content_chars=len(content),
                    hits=len(hits),
                    audit_context=ctx,
                )
        return WriteGuardResult("blocked_project_shared", hits)
    if force_unsafe:
        if record_outcome:
            record("bypassed", surface)
            emit_bypass_audit(
                surface=surface,
                content_chars=len(content),
                hits=len(hits),
                audit_context=audit_context,
            )
        return WriteGuardResult("bypassed", hits)
    if declared:
        covered = exemption_covers(hits)
        if record_outcome:
            emit_exemption_audit(
                surface=surface,
                decision="exempted" if covered else "blocked",
                content_chars=len(content),
                hits=len(hits),
                audit_context={
                    **(audit_context or {}),
                    "exemption": declared_exemption,
                    **({} if covered else {"exemption_refused": "uncovered_pattern"}),
                },
            )
            record("exempted" if covered else "blocked", surface)
        return WriteGuardResult("exempted" if covered else "blocked", hits)
    if record_outcome:
        record("blocked", surface)
    return WriteGuardResult("blocked", hits)
