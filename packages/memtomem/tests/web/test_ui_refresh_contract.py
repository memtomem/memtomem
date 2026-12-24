"""Static guardrails for the shared mm web visual-system refresh."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

STATIC = Path(__file__).parents[2] / "src" / "memtomem" / "web" / "static"


def test_session_event_badge_whitelist_has_matching_css() -> None:
    """Every event type in ``_SESSION_EVENT_BADGE_TYPES`` must have a
    ``.badge-<type>`` rule in style.css. A typo or a type added without its
    class would silently render a real event as a neutral (muted) badge — the
    exact drift the whitelist exists to prevent. This is one-directional on
    purpose: the CSS also defines status badges (active, success, muted, …)
    that are not event types, so the reverse is not a parity error.
    """
    js = (STATIC / "settings-harness.js").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")

    block = re.search(r"_SESSION_EVENT_BADGE_TYPES = new Set\(\[(.*?)\]\)", js, re.DOTALL)
    assert block, "could not locate _SESSION_EVENT_BADGE_TYPES in settings-harness.js"
    whitelist = set(re.findall(r"'([^']+)'", block.group(1)))
    assert whitelist, "the event-type badge whitelist is empty"

    # Capture the whole class suffix (``[a-z0-9_-]+`` including hyphens) so a
    # compound rule like ``.badge-foo-variant`` yields ``foo-variant``, not a
    # false ``foo`` that would wrongly satisfy the whitelist.
    css_badges = set(re.findall(r"\.badge-([a-z0-9_-]+)", css))
    missing = whitelist - css_badges
    assert not missing, f"event-type badge classes missing from style.css: {sorted(missing)}"


def test_refresh_tokens_cover_color_spacing_shape_focus_and_motion() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")

    for token in (
        "--surface-raised:",
        "--surface-subtle:",
        "--border-strong:",
        "--space-1:",
        "--space-8:",
        "--radius-sm:",
        "--radius-lg:",
        "--shadow-sm:",
        "--shadow-md:",
        "--focus-ring:",
        "--motion-fast:",
        "--motion-base:",
    ):
        assert token in css


def test_no_global_opacity_hover_and_mobile_targets_are_pinned() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")

    assert re.findall(r"(?m)^button:hover \{ ([^}]*) \}", css) == ["opacity: 1;"]
    assert not re.search(r"(?m)^button:active[^{]*\{[^}]*opacity: 0", css)
    assert ".tab-btn { min-width: 44px; min-height: 44px; }" in css
    assert 'input:not([type="checkbox"]):not([type="radio"])' in css
    # The phone layout keeps every utility control except help below 340px.
    assert "#settings-btn,\n  #help-toggle { display: none; }" not in css


def test_header_utility_icons_are_dependency_free_inline_svg() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")

    for button_id in ("settings-btn", "theme-toggle", "help-toggle"):
        start = html.index(f'id="{button_id}"')
        end = html.index("</button>", start)
        assert "<svg" in html[start:end]

    assert "⚙️" not in html
    assert ">🌙<" not in html
    assert ">☀️<" not in html


def test_theme_icon_follows_document_theme_without_duplicate_js_state() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")

    assert "data-theme-state" not in html
    assert "data-theme-state" not in js
    assert ':root[data-theme="light"] .theme-icon-moon' in css


def test_settings_mobile_navigation_is_horizontal_chip_row() -> None:
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    refresh = css.split("2026 UI refresh foundation", maxsplit=1)[1]
    mobile = refresh.split("@media (max-width: 520px)", maxsplit=1)[1]

    assert ".settings-nav" in mobile
    assert "flex-direction: row" in mobile
    assert "overflow-x: auto" in mobile
    assert "max-height: none !important" in mobile
    assert ".settings-nav-btn.collapsed-member { display: flex; }" in mobile


def test_index_uses_segmented_work_card_and_guarded_risk_disclosure() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")

    assert 'class="index-mode-toggle" role="tablist"' in html
    assert 'class="card index-panels"' in html
    assert 'class="index-risk-disclosure"' in html
    disclosure = html.split('class="index-risk-disclosure"', maxsplit=1)[1]
    disclosure = disclosure.split("</details>", maxsplit=1)[0]
    assert 'id="index-force-unsafe"' in disclosure
    assert ".index-mode-toggle .btn-ghost.btn-active" in css
    assert ".index-risk-content" in css


def _relative_luminance(hex_color: str) -> float:
    """WCAG relative luminance of a ``#rrggbb`` sRGB color."""
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))

    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def _contrast_on_white(hex_color: str) -> float:
    """Contrast ratio of white (#fff) text over ``hex_color``."""
    lum = _relative_luminance(hex_color)
    return (1.0 + 0.05) / (lum + 0.05)


def _theme_tokens(css: str) -> dict[str, dict[str, str]]:
    """Custom properties per theme, with the light block layered on the base."""
    dark = re.search(r"(?ms)^:root \{(.*?)^\}", css)
    light = re.search(r"(?ms)^:root\[data-theme=\"light\"\] \{(.*?)^\}", css)
    assert dark and light, "each theme needs one token block"
    decl = re.compile(r"(--[\w-]+):\s*([^;]+);")
    base = dict(decl.findall(dark.group(1)))
    return {"dark": base, "light": {**base, **dict(decl.findall(light.group(1)))}}


def _resolve(tokens: dict[str, str], name: str) -> str:
    value = tokens[name]
    while alias := re.fullmatch(r"var\((--[\w-]+)\)", value):
        value = tokens[alias.group(1)]
    return value


def test_each_theme_defines_its_tokens_once() -> None:
    """A second block lower in the file silently wins over the first one."""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^:root \{", css)) == 1
    assert len(re.findall(r"(?m)^:root\[data-theme=\"light\"\] \{", css)) == 1


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_rgb_tokens_match_their_hex_twins(theme: str) -> None:
    """Tints use the ``-rgb`` twin; editing only one of the pair splits the hue."""
    tokens = _theme_tokens((STATIC / "style.css").read_text(encoding="utf-8"))[theme]
    for hex_name, rgb_name in (
        ("--accent", "--accent-rgb"),
        ("--danger", "--danger-rgb"),
        ("--green", "--success-rgb"),
        ("--yellow", "--warning-rgb"),
    ):
        h = _resolve(tokens, hex_name).lstrip("#")
        rgb = ", ".join(str(int(h[i : i + 2], 16)) for i in (0, 2, 4))
        assert _resolve(tokens, rgb_name) == rgb, (theme, hex_name)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_filled_button_accent_meets_aa_contrast(theme: str) -> None:
    """White text on ``--accent-fill`` clears WCAG AA (>=4.5:1) in each theme."""
    tokens = _theme_tokens((STATIC / "style.css").read_text(encoding="utf-8"))[theme]
    assert _contrast_on_white(_resolve(tokens, "--accent-fill")) >= 4.5


def test_filled_controls_consume_the_accessible_fill() -> None:
    """The dark ``--accent`` is a text and tint colour, too light under white,
    so filled controls (base and hover) must use the fill token instead."""
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    dark = _theme_tokens(css)["dark"]
    assert _contrast_on_white(_resolve(dark, "--accent")) < 4.5

    assert ".btn-primary { background: var(--accent-fill, var(--accent));" in css
    assert ".tl-view-btn.tl-view-active { background: var(--accent-fill, var(--accent));" in css
    hover = css.split(".btn-primary:hover {", maxsplit=1)[1].split("}", maxsplit=1)[0]
    assert "--accent-fill" in hover, "hover must derive from the accessible fill"
    assert "white" not in hover, "hover must not lighten toward white (loses contrast)"
