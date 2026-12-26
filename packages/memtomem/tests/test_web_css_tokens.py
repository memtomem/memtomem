"""Sizes, corner radii and colors in ``style.css`` come from its tokens (#4423).

Every literal font size, corner radius and color outside the token blocks is
listed in ``web_css_literals.json`` with the reason it is there. The list is
compared entry by entry, in both directions: a new literal fails, and so does an
entry whose literal is gone. A count would let one literal replace another.

To accept a literal, add its entry under the reason that fits. The failure
message prints it. Named colors (``white``) are not checked.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

import memtomem.web

STYLE = Path(memtomem.web.__file__).with_name("static") / "style.css"
LISTED = Path(__file__).with_name("web_css_literals.json")

COLOR = r"#[0-9a-f]{3,8}\b|\b(?:rgb|hsl)a?\([^()]*\)|\b(?:oklch|oklab|lab|lch|hwb)\([^()]*\)"
LENGTH = (
    r"(?<![\w.#-])(?:\d+\.?\d*|\.\d+)(?:[a-z]+|%)"
    r"|(?<![\w-])(?:xx-small|x-small|small|medium|large|x-large|xx-large|smaller|larger)(?![\w-])"
)
SIZED = re.compile(r"font(-size)?$|border(-[a-z]+)*-radius$")
# A pill and a circle are shapes, not sizes.
SHAPES = {"999px", "50%"}


def _declarations(css: str) -> Iterator[tuple[str, str, str]]:
    """Yield (rule, property, value), with the enclosing at-rules in ``rule``."""
    css = re.sub(r"/\*.*?\*/", " ", css, flags=re.S)
    stack: list[str] = []
    text = ""
    for part in re.split(r"([{};])", css):
        if part not in {"{", "}", ";"}:
            text = " ".join(part.split())
            continue
        if part == "{":
            stack.append(text)
        else:
            name, colon, value = text.partition(":")
            if stack and colon:
                yield " | ".join(stack), name.strip().lower(), value.strip().lower()
            if part == "}":
                stack.pop()
        text = ""
    assert not stack, "unbalanced braces"


def _literals(css: str) -> Counter[str]:
    found: Counter[str] = Counter()
    for rule, name, value in _declarations(css):
        if name.startswith("--") and rule.startswith(":root"):
            continue
        hits = re.findall(COLOR, value)
        if SIZED.search(name):
            hits += [hit for hit in re.findall(LENGTH, value) if hit not in SHAPES]
        for hit in hits:
            found[f"{rule} {{ {name}: {hit} }}"] += 1
    return found


def _expected() -> Counter[str]:
    listed: Counter[str] = Counter()
    for entries in json.loads(LISTED.read_text(encoding="utf-8")).values():
        for entry, count in entries.items():
            assert entry not in listed, f"listed twice: {entry}"
            listed[entry] = count
    return listed


def _check(css: str) -> None:
    found, listed = _literals(css), _expected()
    problems = [f"new literal, use a token: {k} x{n}" for k, n in (found - listed).items()]
    problems += [f"no longer there, drop it: {k} x{n}" for k, n in (listed - found).items()]
    assert not problems, "\n".join(sorted(problems))


def test_every_literal_is_listed() -> None:
    css = STYLE.read_text(encoding="utf-8")
    assert sum(1 for _ in _declarations(css)) > 5000
    _check(css)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("", ".new { font-size: 13px }", id="size"),
        pytest.param("", ".new { font: 600 0.8rem/1.4 serif }", id="shorthand"),
        pytest.param("", ".new { font-size: small }", id="keyword"),
        pytest.param("", ".new { border-radius: var(--radius) 5px }", id="next-to-a-token"),
        pytest.param("", ".new { border-top-left-radius: 5px }", id="one-corner"),
        pytest.param("", ".new { color: var(--text, #abc) }", id="fallback"),
        pytest.param("", ".new { box-shadow: 0 1px 2px rgba(0, 0, 0, .2) }", id="shadow"),
        pytest.param("", ".new { --mine: #abcdef }", id="private-property"),
        pytest.param("", "@media print { .btn-primary { color: #fff } }", id="other-media"),
        pytest.param(".btn-primary {", ".btn-second {", id="moved-to-another-rule"),
        pytest.param("#c43c3c", "#c43c3d", id="same-count"),
        pytest.param("#c43c3c", "var(--danger)", id="stale-entry"),
    ],
)
def test_the_check_notices(old: str, new: str) -> None:
    css = STYLE.read_text(encoding="utf-8")
    changed = css.replace(old, new, 1) if old else f"{css}\n{new}\n"
    assert changed != css
    with pytest.raises(AssertionError, match="new literal|no longer there"):
        _check(changed)


def test_tokens_and_shapes_are_not_literals() -> None:
    css = """:root { --text-xs: 0.786rem; --accent: #4f46e5 }
      .a { font-size: var(--text-xs); border-radius: 999px; color: rgba(var(--accent-rgb), 0.1);
           border-radius: 0; padding: 3px; font: inherit }"""
    assert _literals(css) == Counter()
