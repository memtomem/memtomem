"""Sizes, corner radii and colors in ``style.css`` come from its tokens (#4423).

Every literal font size, corner radius and color outside the token blocks is
listed in ``web_css_literals.json`` with the reason it is there. The list is
compared entry by entry, in both directions: a new literal fails, and so does an
entry whose literal is gone. A count would let one literal replace another. The
reasons are for the reader; no test checks that an entry is under the right one.

To accept a literal, add its entry under the reason that fits. The failure
message prints it. Named colors (``white``) and lengths in custom properties are
not checked.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import tinycss2

import memtomem.web

STYLE = Path(memtomem.web.__file__).with_name("static") / "style.css"
LISTED = Path(__file__).with_name("web_css_literals.json")

FONT = re.compile(r"font(-size)?")
RADIUS = re.compile(r"border(-[a-z]+)*-radius")
# A pill and a circle are shapes, not sizes.
SHAPES = {"999px", "50%"}
SIZE_WORDS = set("xx-small x-small small medium large x-large xx-large smaller larger".split())
COLOR_FUNCTIONS = set("rgb rgba hsl hsla hwb lab lch oklab oklch color".split())
# The blocks that define the tokens, and nothing that only starts like them.
TOKEN_BLOCK = re.compile(r"(?:@[^|]+ \| )?:root(?:\[[^\]]*\])?")
# At-rules whose body is a list of rules; the body of the others is declarations.
NESTING = {"media", "supports", "container", "layer", "keyframes", "-webkit-keyframes"}


def _text(nodes: list[Any]) -> str:
    return " ".join(tinycss2.serialize(nodes).split())


def _declarations(nodes: list[Any], outer: tuple[str, ...] = ()) -> Iterator[tuple[str, Any]]:
    """Yield (rule, declaration), with the enclosing at-rules in ``rule``."""
    for node in nodes:
        assert node.type != "error", f"line {node.source_line}: {node.message}"
        if node.type == "declaration":
            yield " | ".join(outer), node
        elif node.type == "at-rule" and node.content is not None:
            name = f"@{node.lower_at_keyword} {_text(node.prelude)}".strip()
            parse = (
                tinycss2.parse_rule_list
                if node.lower_at_keyword in NESTING
                else tinycss2.parse_blocks_contents
            )
            inner = parse(node.content, skip_comments=True, skip_whitespace=True)
            yield from _declarations(inner, (*outer, name))
        elif node.type == "qualified-rule":
            inner = tinycss2.parse_blocks_contents(
                node.content, skip_comments=True, skip_whitespace=True
            )
            yield from _declarations(inner, (*outer, _text(node.prelude)))


def _own_channels(arguments: list[Any]) -> int:
    """Numbers a color function states itself; ``rgba(var(--accent-rgb), .1)`` has one."""
    count = 0
    for node in arguments:
        if node.type in {"number", "percentage", "dimension"}:
            count += 1
        elif node.type == "function":
            count += _own_channels(node.arguments)
        elif node.type == "() block":
            count += _own_channels(node.content)
    return count


def _hits(nodes: list[Any], *, font: bool, radius: bool) -> Iterator[str]:
    for node in nodes:
        text = _text([node]).lower()
        if node.type == "hash":
            yield text
        elif node.type == "function":
            if node.lower_name in COLOR_FUNCTIONS and _own_channels(node.arguments) > 1:
                yield text
            else:
                yield from _hits(node.arguments, font=font, radius=radius)
        elif node.type == "() block":
            yield from _hits(node.content, font=font, radius=radius)
        elif node.type in {"dimension", "percentage"}:
            if font or (radius and text not in SHAPES):
                yield text
        elif node.type == "ident" and font and node.lower_value in SIZE_WORDS:
            yield text


def _literals(css: str) -> Counter[str]:
    found: Counter[str] = Counter()
    sheet = tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True)
    for rule, declaration in _declarations(sheet):
        name = declaration.lower_name
        if name.startswith("--") and TOKEN_BLOCK.fullmatch(rule):
            continue
        font, radius = bool(FONT.fullmatch(name)), bool(RADIUS.fullmatch(name))
        for hit in _hits(declaration.value, font=font, radius=radius):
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
    assert sum(1 for _ in _declarations(tinycss2.parse_stylesheet(css, True, True))) > 5000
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
        pytest.param(
            "", '.new::before { content: "/*"; color: #abc; --end: "*/" }', id="comment-in-a-string"
        ),
        pytest.param("", '.new::before { content: "}"; color: #abc }', id="brace-in-a-string"),
        pytest.param("", ".new { color: color(display-p3 1 0 0) }", id="color-function"),
        pytest.param("", ".new { color: rgb(calc(255 - 1) 0 0) }", id="nested-function"),
        pytest.param("", ".new { color: rgba(0, 0, 0, var(--a)) }", id="own-channels"),
        pytest.param(
            "", ".new { color: rgba(var(--accent-rgb, 255, 0, 0), .12) }", id="channel-fallback"
        ),
        pytest.param("", ".new { color: #abc", id="unclosed-rule"),
        pytest.param("", ":root .new { --mine: #abc }", id="below-root"),
        pytest.param("", ":root, .new { --mine: #abc }", id="root-and-more"),
        pytest.param("", ".new { font-size: 50% }", id="size-like-a-shape"),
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
           border-radius: 0; padding: 3px; font: inherit }
      .b::before { content: "#abc"; background: url(data:image/svg+xml;fill=#abc) }
      .c { font: var(--text-xs) "Small"; background: URL(data:image/svg+xml,%3Csvg%3E#abc) }"""
    assert _literals(css) == Counter()
