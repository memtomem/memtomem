"""Phone-width layout: nothing overflows sideways, controls stay tappable.

At 390px the header's six 44px controls overflowed by 7px. ``<body>`` then
had a horizontal scroll range and activating a tab scrolled it, shifting
every panel 7px off the left edge (visible on Connections and Index). These
tests pin the fix at the two common phone widths.
"""

from __future__ import annotations

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

# Advanced mode (the autouse fixture's default) also shows Tags and Timeline.
_PROD_TABS = (
    "home",
    "search",
    "sources",
    "context-gateway",
    "index",
    "tags",
    "timeline",
    "settings",
)


def _boot(page, mm_web_url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 844})
    install_default_stubs(page)
    # English labels are the longest the header has to fit.
    goto_after_i18n_init(page, mm_web_url, lang="en")


@pytest.mark.parametrize("width", [320, 360, 390])
def test_no_horizontal_overflow_on_any_tab(page, mm_web_url: str, width: int) -> None:
    _boot(page, mm_web_url, width)
    for tab in _PROD_TABS:
        page.click(f'.tab-btn[data-tab="{tab}"]')
        page.wait_for_timeout(200)
        metrics = page.evaluate(
            """() => ({
                doc: document.documentElement.scrollWidth,
                docScrolled: document.documentElement.scrollLeft,
                body: document.body.scrollWidth,
                header: document.querySelector('header').scrollWidth,
                scrolled: document.body.scrollLeft,
                vw: window.innerWidth,
            })"""
        )
        assert metrics["doc"] <= metrics["vw"], (tab, metrics)
        assert metrics["docScrolled"] == 0, (tab, metrics)
        assert metrics["header"] <= metrics["vw"], (tab, metrics)
        assert metrics["body"] <= metrics["vw"], (tab, metrics)
        assert metrics["scrolled"] == 0, (tab, metrics)


@pytest.mark.parametrize("width", [320, 360, 390])
def test_header_controls_meet_target_size(page, mm_web_url: str, width: int) -> None:
    _boot(page, mm_web_url, width)
    sizes = page.evaluate(
        """() => [...document.querySelectorAll('header button:not(.tab-btn)')]
            .filter(b => b.offsetParent)
            .map(b => { const r = b.getBoundingClientRect();
                        return [b.id, r.width, r.height, r.right]; })"""
    )
    assert sizes
    for btn_id, w, h, right in sizes:
        # WCAG 2.2 SC 2.5.8 (AA) minimum target size is 24x24 CSS px.
        assert w >= 24 and h >= 24, (btn_id, w, h)
        assert right <= width, (btn_id, right)


@pytest.mark.parametrize("width", [320, 390])
def test_every_tab_scrolls_into_view_when_activated(page, mm_web_url: str, width: int) -> None:
    """The tab row is wider than a phone, so activation has to bring a tab in."""
    page.emulate_media(reduced_motion="reduce")
    _boot(page, mm_web_url, width)
    for tab in _PROD_TABS:
        page.evaluate("t => activateTab(t)", tab)
        page.wait_for_function(
            """t => {
                const b = document.querySelector(`.tab-btn[data-tab="${t}"]`);
                const r = b.getBoundingClientRect();
                const row = document.querySelector('.tab-nav').getBoundingClientRect();
                return b.getAttribute('aria-selected') === 'true' && r.width > 0
                  && r.left >= row.left - 1 && r.right <= row.right + 1;
            }""",
            arg=tab,
        )


@pytest.mark.parametrize("width", [320, 360])
def test_header_absorbs_wider_text_by_shrinking_the_logo(page, mm_web_url: str, width: int) -> None:
    """Text metrics vary by platform font; CI's Chromium measures wider.

    Widening the header's text must ellipsize the logo, not push the action
    buttons past the viewport.
    """
    _boot(page, mm_web_url, width)
    page.add_style_tag(content="header h1, .app-mode-toggle { letter-spacing: 1px; }")
    page.wait_for_timeout(50)
    out = page.evaluate(
        """() => {
            const h = document.querySelector('header');
            const btns = [...h.querySelectorAll('button:not(.tab-btn)')]
                .filter(b => b.offsetParent);
            return {header: h.scrollWidth,
                    right: Math.max(...btns.map(b => b.getBoundingClientRect().right))};
        }"""
    )
    assert out["header"] <= width, out
    assert out["right"] <= width, out


def test_help_dot_keeps_a_small_visual_on_touch_widths(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, 390)
    # Help dots render inside data-driven panels; probe the stylesheet with one
    # placed in <main> so the test does not depend on a panel's payload.
    style = page.evaluate(
        """() => {
            const tip = document.createElement('span');
            tip.className = 'help-tip'; tip.tabIndex = 0; tip.textContent = 'i';
            document.querySelector('main').appendChild(tip);
            const cs = getComputedStyle(tip);
            const r = tip.getBoundingClientRect();
            const out = {bg: cs.backgroundImage, w: r.width, h: r.height,
                         ml: cs.marginLeft, mt: cs.marginTop};
            tip.remove();
            return out;
        }"""
    )
    assert style["bg"].startswith("radial-gradient"), style
    # A 24px target (WCAG 2.2 AA) with no negative margins, so the dot's
    # target cannot overlap a neighbouring control.
    assert style["w"] >= 24 and style["h"] >= 24, style
    assert not style["ml"].startswith("-") and not style["mt"].startswith("-"), style


def test_source_group_actions_visible_on_phone_width(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, 390)
    opacity = page.evaluate(
        """() => {
            const header = document.createElement('div');
            header.className = 'source-group-header';
            const actions = document.createElement('div');
            actions.className = 'source-group-actions';
            header.appendChild(actions);
            document.querySelector('main').appendChild(header);
            const o = getComputedStyle(actions).opacity;
            header.remove();
            return o;
        }"""
    )
    assert opacity == "1"
