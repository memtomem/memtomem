"""Cases for mm_core::py, pyjson and filter, with what CPython and memtomem answer.

One JSON array per line: [operation, argument, answer].
"""

import json
import random
import struct
import sys
import unicodedata

from memtomem._runtime_paths import scrub_text
from memtomem.chunking.markdown import _parse_validity_bound
from memtomem.models import (
    InvalidFilterSyntaxError,
    NamespaceFilter,
    ScopeFilter,
    has_namespace_prefix,
    _like_glob_matches,
)
from memtomem.services.search_service import (
    InvalidTemporalBoundError,
    parse_as_of_bound,
    validate_scope_vocabulary,
)
from memtomem.storage.base import parse_tag_filter

rng = random.Random(20261227)
out = sys.stdout


def case(op, argument, answer):
    out.write(json.dumps([op, argument, answer]) + "\n")


def attempt(call, *args):
    try:
        return call(*args)
    except Exception as exc:
        return {"error": str(exc)}


CHARS = [chr(cp) for cp in range(0x110000) if not 0xD800 <= cp <= 0xDFFF]
out.write(json.dumps(["unidata", None, unicodedata.unidata_version]) + "\n")


def runs(member):
    found, start = [], None
    for ch in CHARS + [None]:
        inside = ch is not None and member(ch)
        if inside and start is None:
            start = previous = ord(ch)
        elif inside and ord(ch) == previous + 1:
            previous = ord(ch)
        elif start is not None:
            found.append([start, previous])
            start = previous = ord(ch) if inside else None
    return found


case("isspace", None, runs(str.isspace))
case("isalnum", None, runs(str.isalnum))
case("isprintable", None, runs(str.isprintable))
case("decimal", None, [[ord(c), unicodedata.decimal(c)] for c in CHARS if c.isdecimal()])
for name, change in (
    ("lower_all", str.lower),
    ("casefold_all", str.casefold),
    ("nfc_all", lambda c: unicodedata.normalize("NFC", c)),
):
    case(name, None, [[ord(c), change(c)] for c in CHARS if change(c) != c])
# One character on each side of a capital sigma decides which sigma it becomes.
case("sigma_before", None, runs(lambda c: ("a" + c + "\u03a3").lower()[-1] == "\u03c2"))
case("sigma_after", None, runs(lambda c: ("a\u03a3" + c + "b").lower()[1] == "\u03c2"))

SPECIAL = list(
    "\n\r\t\x0b\x0c\x1c\x1d\x1e\x1f \x85\xa0\u2028\u2029\u200b\u3000\u03a3\u0130\xdf\u1e9e\u212b'"
    "\"\\\x00\x7f\x08\xad_-.+0123456789aeiouAEZ\u0301\u0300\u0327\u0308\u1100\u1161\u11a8\uac00"
    "\ufb01\U0001f600\U00011f04\u0663\uff15"
)
MARKS = [c for c in CHARS if unicodedata.combining(c)]


def text(limit=12):
    pools = (SPECIAL, SPECIAL, CHARS, MARKS)
    return "".join(rng.choice(rng.choice(pools)) for _ in range(rng.randrange(limit)))


for _ in range(30000):
    s = text()
    case("repr", s, repr(s))
    case("strip", s, [s.strip(), s.lstrip(), s.rstrip()])
    case("split", s, s.split())
    case("splitlines", s, s.splitlines())
    case("lower", s, s.lower())
    case("casefold", s, s.casefold())
    case("nfc", s, unicodedata.normalize("NFC", s))
    case("dumps", s, [json.dumps(s), json.dumps(s, ensure_ascii=False)])
    case("scrub", s, scrub_text(s))


def number_text():
    return "".join(rng.choice("0123456789159_+-. eE\u0663nainfty\n") for _ in range(rng.randrange(1, 9)))


for _ in range(40000):
    s = number_text()
    value = attempt(int, s)
    case("int", s, None if isinstance(value, dict) else value)
    value = attempt(float, s)
    case("float", s, None if isinstance(value, dict) else repr(value))
for s in ("nan", " -NaN", "inf", "+Infinity", "infinit", "1_0.5", "1e999", "-1e-999", "1_e5", "0x1p3"):
    value = attempt(float, s)
    case("float", s, None if isinstance(value, dict) else repr(value))


def floats():
    for _ in range(60000):
        yield struct.unpack("<d", rng.randbytes(8))[0]
    for _ in range(60000):
        yield rng.uniform(-2, 2)
    for _ in range(20000):
        yield rng.randrange(-(10**6), 10**6) / rng.choice([2, 8, 32, 64, 1024, 10, 1000, 100000])
    for _ in range(20000):
        yield rng.uniform(1, 10) * 10.0 ** rng.randrange(-8, 20)
    yield from (0.0, -0.0, 1e16, 1e15, 9999999999999998.0, 1e-4, 9.9e-5, 5e-324, 1e22, 1e23)
    yield from (float("inf"), float("-inf"), float("nan"), 0.00005, 0.5, 2.5, 999999.5, 1e5, 1e6)


for x in floats():
    case(
        "number",
        repr(x),
        [f"{x:.2f}", f"{x:.3f}", f"{x:.4f}", repr(round(x, 4)), f"{x:g}", json.dumps(x)],
    )

for _ in range(20000):
    raw = bytes(
        rng.choice([0x41, 0x80, 0xBF, 0xC0, 0xC2, 0xE0, 0xE2, 0xED, 0xA0, 0x9F, 0xF0, 0x90, 0xF4, 0x8F,
                    0xF5, 0xFF, 0xEA, 0xB0])
        for _ in range(rng.randrange(1, 7))
    )
    case("utf8", list(raw), attempt(raw.decode, "utf-8"))


def document(depth=0):
    kind = rng.randrange(9 if depth < 3 else 6)
    if kind == 0:
        return rng.choice([None, True, False])
    if kind == 1:
        return rng.choice([rng.randrange(-(10**20), 10**20), rng.randrange(20)])
    if kind == 2:
        return rng.choice([rng.uniform(-5, 5), float("inf"), -0.0, 1e300, 1e-7])
    if kind < 6:
        return text(6)
    if kind < 8:
        return [document(depth + 1) for _ in range(rng.randrange(4))]
    return {text(4): document(depth + 1) for _ in range(rng.randrange(4))}


def parsed(source):
    try:
        value = json.loads(source)
    except json.JSONDecodeError as exc:
        return {"error": str(exc)}
    try:
        rendered = [json.dumps(value, indent=2), json.dumps(value, ensure_ascii=False)]
        rendered[1].encode()
    except UnicodeEncodeError:
        return {"unsupported": True}
    return rendered


for _ in range(30000):
    source = json.dumps(
        document(), indent=rng.choice([None, 1, 2]), ensure_ascii=rng.random() < 0.5
    )
    case("loads", source, parsed(source))
    for _ in range(3):
        at = rng.randrange(len(source) + 1)
        junk = rng.choice(["", ",", "}", "]", "\\", "\\u12", "\\ud83d", "\\ude00", "\\ud83d\\ude0", '"',
                           "\n", "0", "-", "e", ".", " ", "N", "tru", "{", "[", ":", "\t", "\u3000", "\\u00e9"])
        broken = source[:at] + junk + source[at + rng.randrange(3) :]
        case("loads", broken, parsed(broken))
for source in ("", " ", "\ufeff{}", "NaN", "-Infinity", "-", "1.", "1.e5", "01", "[1,]", '{"a":1,}',
               '{"a":1,"a":2}', "nul", '"\\ud800"', '"\\ud800\\u0041"', '"\\udc00x"', "1e400", "[", "{",
               '"\\u123"', '"\\u1234', '{"a"', '{"a":', '{,}', "[1 2]", "// x"):
    case("loads", source, parsed(source))


def filter_text():
    return "".join(
        rng.choice(["user", "User", "project_", "shared", "local", "*", ",", " ", "%", "_", "\\", "a", "A",
                    "archive:", "!system", "\x00", "\u00dc", "\u00fc", "é", "x", "\x1c"])
        for _ in range(rng.randrange(5))
    )


NAMES = ["user", "project_shared", "project_local", "archive:x", "ARCHIVE:y", "a_b", "axb", "", "\u00fc", "%",
         "\\", "a\x00b", "default", "x", "_"]
PREFIXES = ["archive:", "agent-runtime:", "a_"]
for _ in range(40000):
    s = filter_text()

    def namespace(prefixes):
        parsed_filter = NamespaceFilter.parse(s, prefixes)
        if parsed_filter is None:
            return None
        return [
            list(parsed_filter.namespaces),
            parsed_filter.pattern,
            list(parsed_filter.exclude_prefixes),
            [parsed_filter.matches(name) for name in NAMES],
        ]

    def scope():
        parsed_filter = ScopeFilter.parse(s)
        return [
            list(parsed_filter.scopes),
            parsed_filter.pattern,
            [parsed_filter.matches(name) for name in NAMES],
            parsed_filter.reaches_project_tier(),
        ]

    case("namespace", s, [attempt(namespace, None), attempt(namespace, PREFIXES)])
    case("scope", s, attempt(scope))
    case("vocabulary", s, attempt(validate_scope_vocabulary, s))
    case("tags", s, list(parse_tag_filter(s)))
    case("prefixed", s, [has_namespace_prefix(s, [p]) for p in NAMES])
    listed = [filter_text() for _ in range(rng.randrange(3))]
    try:
        found = NamespaceFilter.parse(listed, PREFIXES)
        answer = [list(found.namespaces), found.pattern, list(found.exclude_prefixes)]
    except InvalidFilterSyntaxError as exc:
        answer = {"error": str(exc)}
    case("namespace_list", listed, answer)

GLOB = "ab_%*\\\x00Aé"
for _ in range(60000):
    pattern = "".join(rng.choice(GLOB) for _ in range(rng.randrange(8)))
    value = "".join(rng.choice(GLOB) for _ in range(rng.randrange(8)))
    case("like", [pattern, value], _like_glob_matches(pattern, value))
case("like", ["*a" * 40 + "b", "a" * 60], _like_glob_matches("*a" * 40 + "b", "a" * 60))


def bound():
    kind = rng.randrange(4)
    if kind == 0:
        return f"{rng.randrange(10000):04}-{rng.randrange(14):02}-{rng.randrange(33):02}"
    if kind == 1:
        return f"{rng.randrange(10000):04}-Q{rng.randrange(6)}"
    if kind == 2:
        base = f"{rng.randrange(1990, 2040)}-{rng.randrange(1, 13):02}-{rng.randrange(28, 32)}"
        return rng.choice(["", " ", "\n"]) + base + rng.choice(["", " ", "\n", "\n\n", "\r"])
    return "".join(rng.choice("0129-Q\u0663 ") for _ in range(rng.randrange(12)))


for _ in range(60000):
    s = bound()
    try:
        case("as_of", s, parse_as_of_bound(s))
    except InvalidTemporalBoundError as exc:
        case("as_of", s, {"error": str(exc)})
    if not s.startswith("9999"):
        case("upper", s, _parse_validity_bound(s, upper=True))
