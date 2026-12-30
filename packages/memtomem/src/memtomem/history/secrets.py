"""Remove secrets from text that is shown to a person or an agent.

The write guard (``memtomem.privacy``) must let ordinary notes through, so it looks for few
shapes. This looks for many more, because the costs are the other way round here: a false
alarm loses a word, a miss gives a secret away. A message that holds a private key or a block
of YAML below a word such as "password" keeps its first line only: where such a value ends is
a guess. Four passes read the rest, each linear in the text:

1. the write guard's own rules, stretched over the whole value;
2. tokens that carry their issuer's prefix, and webhooks;
3. a value that a word such as "password" announces, in code, on a command line or in prose;
4. any long token that looks random and is not a hash, a UUID, a path or a name.

A bare hex string is left alone unless a word next to it says it is secret: in a commit
message it is nearly always a commit or a checksum.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterator

from memtomem import privacy

MARK = "[secret removed]"
_Span = tuple[int, int]


def mask_secrets(text: str) -> tuple[str, int]:
    """``text`` without secrets or e-mail addresses, and how many secrets were removed.

    The result has no hit left under ``privacy.scan_with_escape_views``. A label that the
    write guard knows goes with its value, or a note that quotes ``password=`` would be
    refused. Addresses are not counted: they are private, not secret.
    """
    text, count = _without_blocks(text)
    for _ in range(4):
        spans = _spans(text)
        if not spans:
            break
        count += len(spans)
        text = _cut(text, spans)
    if spans or ("\\" in text and privacy.scan_with_escape_views(text)):
        text, dropped = _drop_paragraphs(text)
        count += dropped
    return _EMAIL.sub(_mask_address, text), count


# ── Values of many lines ──────────────────────────────────────────────

# Without dashes in capitals only: "begin private key rotation" is prose.
_MARKER = r"(BEGIN|END)[\s\\]++(?:[A-Z0-9]{2,12}[\s\\]++){0,3}?PRIVATE[\s\\]++KEY(?![A-Za-z])"
_PEM = re.compile(rf"(?i:--[ \t]?{_MARKER})|{_MARKER}")
# ``password: |`` and ``secret: >-``, with the value on the lines below.
_BLOCK = re.compile(
    r":[ \t]*+(?:[!&]\S{0,60}[ \t]++){0,2}[|>][0-9+-]{0,2}[ \t]*+(?:#[^\n]*+)?(?=\n)"
)
_BLOCK_LABEL = 80
_KEY_PIECE = re.compile(r"[A-Za-z0-9+/=]++")


def _without_blocks(text: str) -> tuple[str, int]:
    """Only the first line of a message that holds a private key or a block with a secret."""
    marker = _PEM.search(text)
    if not marker and not any(_names_secret(text, m.start()) for m in _BLOCK.finditer(text)):
        return text, 0
    title, _, body = text.partition("\n")
    piece = title.strip(" \t>|+*#-\"',\\")
    in_title = _PEM.search(title) or (
        _KEY_PIECE.fullmatch(piece)
        # Above an end without a beginning, one word is the rest of the key.
        and (_mixed(piece) or not piece.isalpha() or (marker and "END" in marker[0].upper()))
    )
    # The key may also begin in the title and go on below it.
    if in_title or not body:
        return MARK, 1
    return f"{title}\n\n{MARK}", 1


def _names_secret(text: str, end: int) -> bool:
    """Whether the label that ends at *end* is one of a secret."""
    label = text[max(0, end - _BLOCK_LABEL) : end].rpartition("\n")[2]
    parts = re.findall(r"[^\W\d_]+", re.sub(r"(?<=[a-z\d])(?=[A-Z])", " ", label).lower())
    if any(part in _LABEL_PARTS or part.endswith(("token", "pwd")) for part in parts):
        return True
    return any(word in label.lower() for word in _LABEL_WORDS)


def _cut(text: str, spans: list[_Span]) -> str:
    out, at = [], 0
    for start, end in spans:
        out += [text[at:start], MARK]
        at = end
    return "".join([*out, text[at:]])


def _spans(text: str) -> list[_Span]:
    """Every secret's place, in order and without overlaps."""
    found = sorted([*_guarded(text), *_tokens(text)])
    found += _announced(text, found)
    merged: list[_Span] = []
    for start, end in sorted(found):
        if merged and end <= merged[-1][1]:
            continue  # Also keeps a chain of wrapped tokens from being followed once for each.
        # Stretched first: the rest of a wrapped token can reach into the next one.
        end = _wrapped_end(text, end)
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        elif end > start:
            merged.append((start, end))
    return merged


_CONTINUED = re.compile(r"(?:\\|(?<=\\))\n[ \t>|]*+[^\s\"'`,;)\]}>\\]++")
_WRAPPED = re.compile(r"\\?\n[ \t>|]*([A-Za-z0-9+/_-]{4,200}={0,2})(?=[\s)\]\"'`.,;]|$)")


def _wrapped_end(text: str, end: int) -> int:
    """Include the rest of a token that was wrapped onto the lines below."""
    while True:
        # A backslash says that the token goes on. Without one, only a long line does.
        rest = _CONTINUED.match(text, end)
        if not rest and end >= 60 and text.rfind("\n", end - 60, end) < 0:
            rest = _WRAPPED.match(text, end)
            if rest and not _mixed(rest[1]):
                rest = None
        if not rest:
            return end
        end = rest.end()


def _drop_paragraphs(text: str) -> tuple[str, int]:
    """Drop each paragraph whose hit has no place in the raw text."""
    parts = re.split(r"(\n\s*\n)", text)
    dropped = 0
    for i in range(0, len(parts), 2):
        if ("\\" in parts[i] and privacy.scan_with_escape_views(parts[i])) or _spans(parts[i]):
            parts[i] = MARK
            dropped += 1
    kept = "".join(parts)
    if _spans(kept) or privacy.scan_with_escape_views(kept):
        return MARK, dropped + 1
    return kept, dropped


# ── What a token looks like ───────────────────────────────────────────

_HEX = re.compile(r"(?:0x)?(?:[0-9a-f]+|[0-9A-F]+)")
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_WORD = re.compile(r"[A-Z]?[a-z]{3,}|(?<![A-Z])[A-Z]{4,}(?=[_=.])")
# ``MODEL_SHA256``, ``search.top_k``, ``storage/helpers.py:471``.
_NAME = re.compile(
    r"[A-Z]{3}[A-Z0-9]*+(?:_[A-Z0-9]++)++|[a-z_]{3}[a-z0-9_]*+(?:[./][a-z_][a-z0-9_]*+)++(?::\d+)?"
    r"|[\w./-]+\.(?:py|md|js|ts)(?::\d+)?"
)
_SEPARATORS = "-_/+.=~%"
_SAMPLE = 120


def _mixed(value: str) -> bool:
    """A digit among letters, or capitals inside a word: not an ordinary word."""
    letters = any(c.isalpha() for c in value)
    digits = any(c.isdigit() for c in value)
    return letters and (digits or (value != value.lower() and value[1:] != value[1:].lower()
                                   and value != value.upper()))  # fmt: skip


def _random(value: str, least: int = 20) -> bool:
    """Whether a token reads as drawn at random rather than as words joined together."""
    value = value.strip(_SEPARATORS)
    if len(value) < least or any(p.fullmatch(value) for p in (_HEX, _UUID, _NAME)):
        return False
    value = value[:_SAMPLE]
    size = len(value)
    joined = sum(c in _SEPARATORS for c in value)
    seen = Counter(value)
    entropy = -sum(n / size * math.log2(n / size) for n in seen.values())
    if joined > max(1, size // 6) or entropy < min(3.3, math.log2(size) - 0.9):
        return False
    wordy = _wordy(value)
    numbers = len(re.findall(r"\d+", value))
    if not joined and numbers >= max(3, size // 10):
        return True  # of any alphabet, also of one with only small letters or capitals
    small, capital = any(c.islower() for c in value), sum(c.isupper() for c in value) / size
    if numbers and small and capital:
        return wordy < (0.65 if joined <= 1 else 0.5)
    # A capital and then a small letter begins a Word, so that change says nothing.
    turns = len(re.findall(r"(?=[a-z][A-Z\d]|[A-Z]\d|\d[A-Za-z])", value))
    if numbers:
        return joined <= size // 10 and turns >= 0.2 * size and wordy < 0.65
    return joined <= 1 and 0.15 < capital < 0.8 and turns >= 0.08 * size and wordy < 0.65


def _wordy(value: str) -> float:
    """The share of a token that is in runs that could be words."""
    return sum(map(len, _WORD.findall(value))) / len(value)


# ── 1. The write guard's rules ────────────────────────────────────────

# A rule says that there is a secret, not where it ends, and guessing the end from quotes and
# delimiters has let the rest of one through. So the rest of the line goes too.
_SEPARATOR = re.compile(r"[:=]")
_VALUE_START = re.compile(r"[:=]+>?\s*(\"\"\"|'''|[\"'`]?)")
_TOKEN_REST = re.compile(r"[^\s\"'`,;)\]}>]*")
_MAX_VALUE = 4_000


def _guarded(text: str) -> Iterator[_Span]:
    done = 0
    for start, end in sorted(hit.span for hit in privacy.scan(text)):
        # Before anything is skipped: the value of a label in a masked line may go on below it.
        end = max(end, _last_line(text, start, end))
        if end > done:
            done = _line_end(text, end)
            yield start, done


def _last_line(text: str, start: int, end: int) -> int:
    """A place in the last line of the value, which may be below the line of the hit."""
    separator = _SEPARATOR.search(text, start, end)
    value = separator and _VALUE_START.match(text, separator.start())
    if not value:
        return end
    # YAML, and people, put the value on the next line that has one.
    at, quote = value.end(), value[1]
    closing = at
    while quote and (closing := text.find(quote, closing, at + _MAX_VALUE)) >= 0:
        before = text[at:closing]
        if (len(before) - len(before.rstrip("\\"))) % 2 == 0:
            return closing + len(quote)
        closing += 1
    return at


def _match_end(pattern: re.Pattern[str], text: str, at: int) -> int:
    match = pattern.match(text, at)
    return match.end() if match else at


def _line_end(text: str, at: int) -> int:
    end = text.find("\n", at)
    return len(text) if end < 0 else end


# ── 2. Known tokens ──────────────────────────────────

_RUN = re.compile(r"[A-Za-z0-9_+/=~%-]+(?:\.[A-Za-z0-9_+/=~%-]+)*")
_SHORTEST = 16


def _any(words: str) -> str:
    return "|".join(re.escape(w) for w in sorted(words.split(), key=len, reverse=True))


# Prefixes that nothing else starts with; twelve characters after one are enough.
_CERTAIN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + _any(
        "sk-ant- sk-proj- sk-svcacct- sk-admin- sk-or-v1- sk-lf- pk-lf- lsv2_pt_ lsv2_sk_ nvapi- "
        "pplx- tgp_v1_ tvly- gsk_ api_org_ wandb_v1_ ghp_ gho_ ghu_ ghs_ ghr_ github_pat_ "
        "glpat- gldt- glrt- glcbt- glptt- glft- gloas- glsoat- glimt- glagent- glffct- GR1348941 "
        "xoxb- xoxp- xoxa- xoxr- xoxs- xoxo- xoxc- xoxd- xoxe- xoxe.xoxp- xoxe.xoxb- xapp- "
        "pypi-AgE rubygems_ dop_v1_ doo_v1_ dor_v1_ xkeysib- xsmtpsib- sk_live_ sk_test_ sk_prod_ "
        "rk_live_ rk_test_ whsec_ sq0atp- sq0csp- shpat_ shpca_ shppa_ shpss_ lin_api_ lin_oauth_ "
        "PMAK- sntrys_ sntryu_ glsa_ glc_eyJ dp.pt. dp.st. dp.ct. dp.sa. hvs. hvb. hvr. pul- "
        "pscale_tkn_ pscale_oauth_ pscale_pw_ AGE-SECRET-KEY-1 ops_eyJ dt0c01. NRAK- ya29. "
        "GOCSPX- ABSK HRKU-AA rdme_ shippo_live_ shippo_test_ duffel_live_ duffel_test_ EZAK EZTK "
        "fio-u- sgp_ fm1a_ fm1r_ fm2_ figd_ nfp_ vcp_ sbp_ sb_secret_ pnu_ ATATT3 ATCTT3 ATBB "
        "CLOJARS_ sha256~ amzn.mws. FLWSECK CCIPAT_ bkua_ dckr_pat_ dckr_oat_ tskey- phx_ "
        "ctx7sk- LTAI AKCp cmVmd AIza EAACEdEose0cBA s-s4t2ud- s-s4t2af- sm_aat_ sm_pat_ sm_sat_ "
        "bedrock-api-key- eyJhbGciOi eyJrIjoi ZXlKaGJHY2lPaU"
    )
    + r")(?=[A-Za-z0-9_+/=~%.-]{12})"
)
# Prefixes that ordinary names have too; what follows has to look random.
_LIKELY = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    + _any(
        "sk- pk- csk- xai- r8_ hf_ jina_ fw_ re_ key- npm_ SG. secret_ ntn_ pat- pat dapi "
        "ico- tfp_ squ_ sqp_ sqa_ cfut_ cfat_ v1.0- fo1_ api- API- SK AC EAAA EAAC EAAM AKIA ASIA "
        "ABIA ACCA A3T A3- tk- vercel_ phc_ mg- live_ test_ pk_live_ pk_test_ eyJ"
    )
    + r")([A-Za-z0-9_+/=~%.-]{16,512})"
)
_WHOLE = re.compile(
    # Telegram, Discord, HashiCorp Cloud, Google refresh, Azure AD, Mapbox, and 1Password.
    r"(?<![\w:])\d{8,10}:[A-Za-z0-9_-]{30,64}(?![A-Za-z0-9_-])"
    r"|(?<![\w.-])[MNO][A-Za-z0-9_-]{22,27}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,64}"
    r"|(?<![\w.-])[A-Za-z0-9]{14}\.atlasv1\.[A-Za-z0-9_=-]{40,128}"
    r"|(?<![\w/])1//0[A-Za-z0-9_-]{20,256}"
    r"|(?<![\w.~-])[A-Za-z0-9_~.]{3}\dQ~[A-Za-z0-9_~.-]{31,34}"
    # A webhook's address is its password.
    r"|hooks\.slack\.com/[A-Za-z]{1,20}/[^\s\"'`<>)\]]{10,256}"
    r"|discord(?:app)?\.com/api/webhooks/[^\s\"'`<>)\]]{10,256}"
    r"|webhook\.office\.com/[^\s\"'`<>)\]]{10,512}"
    r"|hooks\.zapier\.com/hooks/[^\s\"'`<>)\]]{10,256}"
    r"|api\.telegram\.org/bot[^\s\"'`<>/]{10,256}"
)
_USERINFO = re.compile(
    r"(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,30}://([^\s/:@\"'<>]{0,256})"
    r"(?::([^\s/\"'<>]{1,256}))?@"
    # The same without a scheme, as in ``ftp bob:X@host``.
    r"|(?<![\w./:@-])([\w.-]{1,64}):([^\s/:\"'<>@]{3,256})@(?=[\w-]{1,63}\.\w)"
)
_PLACEHOLDER = re.compile(
    r"(?i)[*x.•#]+|<.*|[$%{\[].*|(?:(?:your|my|the|some|test|new|old|db)[_-]?)?"
    r"(?:pass(?:word|wd)?|pwd|pw|secret|token|key|user(?:name)?|value|foo|bar|baz|none|null|nil|true|"
    r"false|undefined|empty|str|string|bytes|int|bool|any|object|redacted|removed|hidden|masked)"
    r"[*.]*"
)
_CHECKSUM = re.compile(r"sha(?:1|224|256|384|512)[-=]|md5[-=]", re.IGNORECASE)


def _tokens(text: str) -> Iterator[_Span]:
    for match in _WHOLE.finditer(text):
        yield match.span()
    if "@" in text:
        for match in _USERINFO.finditer(text):
            name, password = match[1], match[2]
            if name is None:
                if not _PLACEHOLDER.fullmatch(match[4]):
                    yield match.span(4)
            elif password is None:
                if len(name) >= 16 and _mixed(name):
                    yield match.start(1), match.end() - 1
            elif not _PLACEHOLDER.fullmatch(password):
                yield match.start(1), match.end() - 1
    for run in _RUN.finditer(text):
        if run.end() - run.start() >= _SHORTEST:
            yield from _in_run(text, *run.span())


def _in_run(text: str, start: int, end: int) -> Iterator[_Span]:
    known = _CERTAIN.search(text, start, end)
    if known:
        yield known.start(), end
        end = known.start()
    at = start
    while likely := _LIKELY.search(text, at, end):
        if _HEX.fullmatch(likely[1]) and len(likely[1]) >= 32 or _random(likely[1], 14):
            yield likely.start(), end
            return
        at = likely.start(1)
    if end - start < 20 or _is_checksum(text, start, end):
        return
    run = text[start:end]
    if end - start >= 30 and not _path_like(run) and _random(run, 30):
        yield start, end
        return
    at = start
    for part in re.split(r"([./=])", run):
        if len(part) >= 20 and _random(part):
            yield at, end
            return
        at += len(part)


def _path_like(run: str) -> bool:
    return any(len(p) > 4 and p.isalpha() and p[1:].islower() for p in re.split(r"[/.]", run)[:-1])


def _is_checksum(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 12) : start].lower()
    return bool(_CHECKSUM.match(text, start, end)) or before.endswith(
        ("h1:", "sha1:", "sha256:", "sha384:", "sha512:", "md5:", "integrity ")
    )


# ── 3. Announced values ───────────────────────────────────────────────

# What follows one of these is hidden even when it is a short word.
_PASSWORD_WORDS = (
    *(
        "password",
        "passwd",
        "passphrase",
        "passcode",
        "passwort",
        "kennwort",
        "pwd",
        "pw",
        "p/w",
        "pass",
        "pin",
    ),
    *("contraseña", "contrasena", "mot de passe", "senha", "пароль"),
    *("비밀번호", "비번", "암호", "패스워드", "パスワード", "暗証番号", "密码", "密碼", "口令"),
)
# After these it has to look like a token.
_KEY_WORDS = (
    *(
        "token",
        "_pat",
        "secret",
        "credential",
        "creds",
        "key",
        "signature",
        "sig",
        "auth",
        "cookie",
    ),
    *("session", "bearer", "basic", "otp", "webhook", "jwt", "sas", "dsn"),
    *("토큰", "시크릿", "비밀키", "키", "인증", "トークン", "キー", "鍵", "令牌", "密钥", "密鑰"),
)
_LOGIN_WORDS = ("login", "log in", "sign in", "credential", "creds", "account", "로그인", "계정")

# Possessive: giving characters back could only find a shorter name.
_IDENTIFIER_REST = r"[A-Za-z0-9_-]{0,40}+"
_ABOUT = (
    r"(?:\s*\([^)\n]{0,60}\)|\s+(?:for|on|of|in|at|from|used\s+by)\s+(?:the\s+|our\s+)?"
    r"[^\s,;]{1,60}(?:\s+[\w.-]{1,30}){0,2}?)?"
)
_LINK = re.compile(
    _IDENTIFIER_REST + r"[*_~`]{0,3}\\{0,3}[\"']?" + _ABOUT + r"[*_~`]{0,3}(?:"
    # code, configuration, tables
    r"(?P<sign>[ \t]{0,8}(?:=>|:=|->|→|⇒|==|=|:|：|\|)\s{0,8})"
    # prose
    r"|(?P<verb>(?:(?:\s+(?:is|was|has\s+been|got))?\s+(?:re)?(?:set|changed|rotated|updated|switched)"
    r"\s+to|\s+(?:is|was|are|were|be|will\s+be|should\s+be|became|equals|ist|es|est|é|это))"
    r"(?:\s+(?:now|still|currently|just|simply|set\s+to|always)){0,2}\s*[:=]?\s+)"
    r"|(?P<particle>\s?(?:는|은|이|가|을|를|도|は|が|を|も|是|为|為)\s{0,3}(?:현재|지금|아직|바로|今|现在)?\s{0,3}[:：]?\s{0,3})"
    r")",
    re.IGNORECASE,
)
_GAP = re.compile(
    _IDENTIFIER_REST + r"[*_~`]{0,3}\\{0,3}[\"']?(?P<gap>\s{1,4}(?:(?:to|with|as)\s{1,4})?)",
    re.IGNORECASE,
)
_LONGEST = 160
_LONGEST_QUOTED = 300
_VALUE = re.compile(
    # Up to the same quote. A backslash before the first one means that the last has one too.
    r"[*_]{0,2}(?:(\\{1,3})?(?P<quote>[\"'`])"
    r"(?P<quoted>(?:(?(1)(?!)|\\[^\n])|(?!\\{0,3}(?P=quote))[^\n]){1,"
    + str(_LONGEST_QUOTED)
    + r"})|[“‘「『«](?P<curly>[^\n”’」』»]{1,"
    + str(_LONGEST_QUOTED)
    + r"})"
    r"|(?P<bare>[^\s\"'`“”‘’<>「」\u3000-\u30ff\u3400-\u9fff\uac00-\ud7a3]{1,"
    + str(_LONGEST)
    + r"}))"
)
# ``X is the password``, ``use X as the password``, ``X 가 비밀번호``.
_BEING = frozenset(("is", "as", "was", "being"))
_INNER = re.compile(r"[^\"'`()\[\]*,.:;\s](?:[!-~]*[^\"'`()\[\]*,.:;\s\u0080-\uffff])?")
_WITH_PARTICLE = re.compile(r"([!-~]{5,100}?)(?:이|가|를|을|는|은|が|を|は|是)?")
# ``admin / X`` near a word such as "login". Looks ahead, so that pairs may overlap.
_PAIR = re.compile(r"(?<![\w./:-])(?=[\w.@+-]{2,60}\s?[/:]\s?([^\s/\"'`,]{5,128}))")
_NEAR = 80
_TYPED = re.compile(r"(?<![\w./:=@#$%^&*!?~+-])[A-Za-z0-9!@#$%^&*?~+]{6,64}(?![\w/=.-]\w)")
_PHRASE = re.compile(
    r"(?i)(?:seed|recovery|secret|backup|mnemonic)(?:\s+(?:phrase|words))?[\"']?\s*(?:is|are|:|=)\s*[\"']?"
    r"([a-z]+(?:[ ,]{1,2}[a-z]+){10,24})"
)
_CODE_SENT = re.compile(
    r"(?i)(?:otp|(?:verification|security|one[- ]time|2fa|mfa|login|auth(?:entication)?)\s+(?:pass)?code|"
    r"인증\s?번호|確認コード|验证码)(?:\s?(?:is|was|:|=|는|은|は|是)){0,2}\s{0,3}[\"'`]?(\d{4,8})(?!\d)"
)
_FLAGS = re.compile(
    r"(?i)\s(?:-u|--user|--proxy-user)[ =]+[\"']?[^\s:\"']{0,64}:([^\s\"']{3,256})"
    r"|\bsshpass\s+-p\s*[\"']?([^\s\"']{3,256})"
    r"|\bredis-cli\s[^\n]{0,80}?-a\s+[\"']?([^\s\"']{3,256})"
    r"|\bmysql(?:dump|admin)?\s[^\n]{0,80}?\s-p[\"']?([^\s\"']{3,256})"
    r"|(?<![\w/])/user:\S{1,100}\s+([^\s\"']{3,256})"
    r"|\b(?:requirepass|masterauth)\s+[\"']?([^\s\"']{3,256})"
    r"|\bidentified\s+by\s+[\"']([^\s\"']{3,256})"
    r"|\blogin\s+\S{1,100}\s+password\s+[\"']?([^\s\"']{1,256})"
)
_HEADER = re.compile(
    r"(?i)authorization[\"']?\s{0,3}[:=]\s{0,3}[\"']?(?:[a-z][\w-]{1,30}\s{1,3})?([\w+/=.~-]{8,512})"
)
_FLAG_HINTS = (
    *("-u", "--", "sshpass", "redis-cli", "mysql", "login", "/user:", "requirepass"),
    *("masterauth", "identified"),
)
# Words with a digit or odd capitals that follow "password" or "token" in ordinary prose.
_TERMS = re.compile(
    r"(?i)(?:sha|md|aes|rsa|hs|rs|es|ps|ed|curve|pbkdf|argon|scrypt|bcrypt|blake|base|utf|oauth|"
    r"oidc|saml|rfc|http|https|tls|ssl|ipv|x|v|py|python|win|gpt|o|q|h|s|p|c|k|n|gh|issue|step|"
    r"phase|line|test|foo|bar|user|key|token|arg|param|field|col|row|v?\d+\.)[-_/]?\d+[\w.-]{0,8}"
    r"|github|gitlab|openai|javascript|typescript|postgresql|mysql|sqlite|graphql|macos|ios|"
    r"\d+(?:st|nd|rd|th|s|ms|kb|mb|gb|x|h|d)|\d{4}-\d\d-\d\d\S*|#\d+"
)
# A plain word after "the password is" may be the password or say something about it.
_SAYS = re.compile(
    r"(?i)(?:a|an|the|not|no|never|now|then|also|only|just|still|always|already|too|very|so|as|at|"
    r"are|is|was|were|has|have|had|can|will|must|may|those|these|its|their|them|they|any|all|each|"
    r"every|which|by|for|from|in|into|of|on|or|and|to|with|without|if|when|where|what|that|this|it|its|one|"
    r"being|been|there|here|used|sent|set|kept|read|shown|given|known|hidden|broken|written|forbidden|taken|plaintext|cleartext|correct|incorrect|wrong|weak|strong|long|short|"
    r"plain|clear|safe|right|good|bad|new|old|same|different|missing|null|none|blank|"
    r"\w+(?:ed|ing|able|ible|al|ory|ary|ive|ent|ant|id|ly|ful|ous|less))"
)
_CLAUSE_END = re.compile(r"\s*(?:$|[.,;:!?)\]}]|\n|입니다|이다|이에요|예요|임|이고|です|だ|。|，)")
_CODE = re.compile(r"[({\[]|^(?:self|os|cls|this|config|settings|args|env)\.|^[$%<&]|::|://|\.\.")


def _announced(text: str, found: list[_Span]) -> Iterator[_Span]:
    """Skips what ``found`` holds already, or a long run of labels would be read many times."""
    lowered = text.lower()
    if len(lowered) != len(text):  # a few capitals become two characters
        lowered = "".join(c.lower() if len(c.lower()) == 1 else c for c in text)
    for words, strict in ((_PASSWORD_WORDS, False), (_KEY_WORDS, True)):
        for word in words:
            at, done, read, known = -1, 0, 0, iter(found)
            start, end = next(known, _NOWHERE)
            while (at := lowered.find(word, at + 1)) >= 0:
                while end <= at:
                    start, end = next(known, _NOWHERE)
                if start <= at or at < done:
                    continue
                if len(word) <= 4 and word.isascii() and not _stands_alone(text, at, word):
                    continue
                for first, last in _after(text, at, at + len(word), word, strict):
                    if last - first >= _LONGEST - 8:
                        last = _match_end(_TOKEN_REST, text, last)
                    done = max(done, last)
                    yield first, last
                yield from _ahead(text, at, strict)
                if not strict and word not in ("pass", "pin"):
                    first, last = _around(text, at, at + len(word), _NEAR)
                    for typed in _near(text, max(first, read), last):
                        yield typed
                        read = typed[1]
                    read = max(read, last)
    for word in _LOGIN_WORDS:
        at = -1
        read = paired = 0
        while (at := lowered.find(word, at + 1)) >= 0:
            first, last = _around(text, at, at, 200)
            if word in _LOGIN_WORDS[:3]:
                for typed in _near(text, max(first, read), last):
                    yield typed
                    read = typed[1]
            for pair in _PAIR.finditer(text, max(first, paired), last):
                value = _trimmed(pair[1])
                if _secret_word(value, 6) and not _CODE.search(value):
                    yield pair.start(1), pair.start(1) + len(value)
            read, paired = max(read, last), max(paired, last)
    yield from _columns(text, lowered)
    for pattern, hints in (
        (_FLAGS, _FLAG_HINTS),
        (_HEADER, ("authorization",)),
        (_PHRASE, ("seed", "phrase", "mnemonic")),
        (_CODE_SENT, ("otp", "code", "인증", "確認", "验证")),
    ):
        if not any(w in lowered for w in hints):
            continue
        for flag in pattern.finditer(text):
            group = flag.lastindex or 0
            digits = pattern is not _CODE_SENT and flag[group].isdigit()
            if not digits and not _PLACEHOLDER.fullmatch(flag[group]):
                yield flag.span(group)


_NOWHERE = (1 << 62, 1 << 62)
_HEADING = re.compile(
    "|".join((*_PASSWORD_WORDS[:7], *_PASSWORD_WORDS[11:], "token", "secret", "key"))
)
# In the label of a block. A short word has to be a part of its own: not ``hotkey``, ``author``
# or ``tokenizer``. A long one, or one of another script, may be anywhere.
_LABEL_WORDS = tuple(
    word
    for word in (*_PASSWORD_WORDS, *_KEY_WORDS)
    if len(word) >= (6 if word.isascii() and word.isalpha() else 2) and word != "_pat"
)
_LABEL_PARTS = frozenset(
    (*_PASSWORD_WORDS, *_KEY_WORDS, "pat", "tokens", "dbpass")
    + ("apikey", "accesskey", "privatekey", "sshkey", "secretkey")
)
# Possessive, and the dash looked for afterwards: backtracking in a long line took cubic time.
_RULE = re.compile(r"\n[ \t:|-]++(?=\n)")


def _columns(text: str, lowered: str) -> Iterator[_Span]:
    """The cells below a table heading such as "password"."""
    at = 0
    while rule := _RULE.search(text, at):
        at = rule.end()
        if "-" not in rule[0]:
            continue
        heading = lowered[lowered.rfind("\n", 0, rule.start()) + 1 : rule.start()]
        secret = {i for i, cell in enumerate(heading.split("|")) if _HEADING.search(cell)}
        while secret and text[at : at + 1] == "\n":
            end = _line_end(text, at + 1)
            row = text[at + 1 : end]
            if "|" not in row:
                break
            cell_at = at + 1
            for i, cell in enumerate(row.split("|")):
                value = cell.strip(" \t`*")
                if i in secret and _secret_word(value, 5):
                    first = cell_at + cell.find(value)
                    yield first, first + len(value)
                cell_at += len(cell) + 1
            at = end


def _stands_alone(text: str, at: int, word: str) -> bool:
    """``dbPass`` and ``pin``, not ``bypass``, ``passes`` or ``monkey``."""
    before, after = text[max(0, at - 1) : at], text[at + len(word) : at + len(word) + 1]
    if word in ("pass", "pw", "pin", "_pat") and after.isascii() and after.isalpha():
        return False
    return word == "_pat" or not before.isalpha() or not before.isascii() or text[at].isupper()


def _after(text: str, start: int, end: int, word: str, strict: bool) -> Iterator[_Span]:
    link = _LINK.match(text, end) or _GAP.match(text, end)
    if not link or (word in ("pass", "pw", "pin") and link.lastgroup == "gap"):
        return
    value = _VALUE.match(text, link.end())
    if not value:
        return
    how = link.lastgroup
    if how == "gap" and text[max(0, start - 30) : start].rpartition(" ")[2].startswith("--"):
        how = "sign"
    group = value.lastgroup or "bare"
    if group == "quote":
        group = "quoted"
    said = value[group]
    first = value.start(group)
    if group == "bare":
        said = _trimmed(said)
    last = first + len(said)
    if group != "bare" and len(said) >= _LONGEST_QUOTED:
        last = _line_end(text, last)
    if not said or _PLACEHOLDER.fullmatch(said):
        return
    if word == "pin":
        if said.isdigit() and len(said) >= 4:
            yield first, first + len(said)
        return
    if strict:
        if (
            "sha" in (name := text[start : link.start(link.lastgroup or 0)].lower())
            or "hash" in name
        ):
            return  # ``TOKENIZER_SHA256 = ...``
        if how == "gap" and word not in ("bearer", "basic", "auth") and not _random(said, 12):
            if not (_HEX.fullmatch(said) and len(said) >= 32) and not _UUID.fullmatch(said):
                return
        if _token_like(said, 16 if word in ("key", "키", "キー", "session", "sig") else 8):
            yield first, last
        return
    if group != "bare":
        if how != "gap" and len(said) >= 4 and word != "pass" or _secret_word(said, 5):
            yield first, last
    elif _CODE.search(said) and not _random(said, 12):
        return
    elif _secret_word(said, 5, loose=how != "gap") or (
        how != "gap" and len(said) >= 4 and said.isdigit()
    ):
        yield first, first + len(said)
    elif how in ("verb", "particle", "sign") and said.isalpha() and said.islower():
        if _SAYS.fullmatch(said) or len(said) < 5 or word == "pass":
            return
        if word == "passphrase":
            rest = re.compile(r"[^\n.,;]{0,120}").match(text, first)
            yield first, rest.end() if rest else first
        elif how == "sign" or _CLAUSE_END.match(text, first + len(said)):
            yield first, first + len(said)


def _ahead(text: str, at: int, strict: bool) -> Iterator[_Span]:
    """A value that comes before its name."""
    from_ = max(0, at - 140)
    words = list(re.finditer(r"\S+", text[from_:at]))[-5:]
    found = None
    for value, link in zip(words, words[1:]):
        if link[0].lower() in _BEING and value[0].isascii() and 5 <= len(value[0]) <= 100:
            found = value
    # Korean and Japanese put a particle after the value: attached, or a word of its own.
    if not found and words and not text[at].isascii():
        near = words[-2:] if len(words[-1][0]) < 4 else words[-1:]
        found = near[0] if _WITH_PARTICLE.fullmatch(near[0][0]) else None
    if not found:
        return
    inner = _INNER.search(found[0])
    said = inner[0] if inner else ""
    likely = _token_like(said, 10) if strict else _secret_word(said, 5)
    if inner and likely and not _CODE.search(said):
        yield from_ + found.start() + inner.start(), from_ + found.start() + inner.end()


def _around(text: str, start: int, end: int, after: int) -> _Span:
    """The part of the line around ``start:end``, without looking for its far ends."""
    first = max(0, start - _NEAR)
    last = text.find("\n", end, end + after)
    return max(first, text.rfind("\n", first, start) + 1), end + after if last < 0 else last


def _near(text: str, first: int, last: int) -> Iterator[_Span]:
    """Anything beside such a word that somebody could have typed as a password."""
    done = first
    for match in _TYPED.finditer(text, first, last):
        if match.start() < done:
            continue  # In the rest of the last one.
        if _secret_word(match[0], 6) and re.search(r"\d\W*$|\d\d|\d.*[!@#$%^&*?]", match[0]):
            done = _match_end(_TOKEN_REST, text, match.end())
            yield match.start(), done


def _trimmed(value: str) -> str:
    return value.rstrip(".,;:!?)]}*|\\") or value


def _secret_word(value: str, least: int, loose: bool = False) -> bool:
    """A password somebody could have chosen: letters with digits, signs or odd capitals."""
    if len(value) < least or _TERMS.fullmatch(value) or _PLACEHOLDER.fullmatch(value):
        return False
    if re.fullmatch(r"[A-Za-z]+(?:[-_./'][A-Za-z]+)+|v?\d+(?:\.\d+)+\S{0,8}", value):
        return False  # ``read-only``, ``config.toml``, ``1.2.3``
    if not loose and re.fullmatch(r"(?:[A-Z]?[a-z]+)(?:[A-Z][a-z]+)+|[A-Z][A-Z_]+s?", value):
        return False  # ``SecretStr``, ``PASSWORD``
    letters = any(c.isalpha() for c in value)
    return letters and (_mixed(value) or any(c in "!@#$%^&*?~+" for c in value))


def _token_like(value: str, least: int) -> bool:
    value = value.strip(_SEPARATORS)
    if (
        any(c.isspace() for c in value)
        or len(value) < least
        or _CODE.search(value)
        or _TERMS.fullmatch(value)
        or _NAME.fullmatch(value)
    ):
        return False
    if _HEX.fullmatch(value) or _UUID.fullmatch(value):
        return len(value) >= 16 and _mixed(value)
    if _random(value, least):
        return True
    joined = sum(c in _SEPARATORS for c in value)
    if len(value) >= 16:
        return _mixed(value) and joined <= len(value) // 7 and _wordy(value) < 0.75
    # Three numbers in one word: ``k8s-node-1`` is a name, ``x7Qp2mL9wR4t`` is not.
    return len(value) >= 12 and len(re.findall(r"\d+", value)) >= 3 and joined <= 1


# ── Addresses ─────────────────────────────────────────────────────────

_EMAIL = re.compile(
    r"(?<![\w.%+-])[\w.%+'-]{1,64}@(?:[^\W_](?:[\w-]{0,62})\.){1,6}([^\W\d_]{2,24})(?![\w@-])"
)
# ``unit@name.service`` and ``icon@2x.png`` have the shape of an address.
_NOT_A_DOMAIN = frozenset(
    ("service", "timer", "socket", "mount", "target", "slice", "png", "jpg", "jpeg", "gif")
    + ("svg", "webp", "js", "ts", "css", "py", "json", "md")
)


def _mask_address(match: re.Match[str]) -> str:
    if match[1].casefold() in _NOT_A_DOMAIN or match[0].startswith("git@"):
        return match[0]
    return "[email]"
