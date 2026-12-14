"""Phone-width layout: nothing overflows sideways, controls stay tappable.

At 390px the header's six 44px controls overflowed by 7px. ``<body>`` then
had a horizontal scroll range and activating a tab scrolled it, shifting
every panel 7px off the left edge (visible on Connections and Index). These
tests pin the fix at the two common phone widths.
"""

from __future__ import annotations

import pytest

from .conftest import install_default_stubs

pytestmark = pytest.mark.browser

_PROD_TABS = ("home", "search", "sources", "context-gateway", "index", "settings")


def _boot(page, mm_web_url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 844})
    install_default_stubs(page)
    page.goto(mm_web_url)
    page.wait_for_selector(".tab-nav .tab-btn", timeout=5_000)


@pytest.mark.parametrize("width", [360, 390])
def test_no_horizontal_overflow_on_any_tab(page, mm_web_url: str, width: int) -> None:
    _boot(page, mm_web_url, width)
    for tab in _PROD_TABS:
        page.click(f'.tab-btn[data-tab="{tab}"]')
        page.wait_for_timeout(200)
        metrics = page.evaluate(
            """() => ({
                body: document.body.scrollWidth,
                header: document.querySelector('header').scrollWidth,
                scrolled: document.body.scrollLeft,
                vw: window.innerWidth,
            })"""
        )
        assert metrics["header"] <= metrics["vw"], (tab, metrics)
        assert metrics["body"] <= metrics["vw"], (tab, metrics)
        assert metrics["scrolled"] == 0, (tab, metrics)


@pytest.mark.parametrize("width", [360, 390])
def test_header_controls_meet_target_size(page, mm_web_url: str, width: int) -> None:
    _boot(page, mm_web_url, width)
    sizes = page.evaluate(
        """() => [...document.querySelectorAll('header button')]
            .filter(b => b.offsetParent)
            .map(b => { const r = b.getBoundingClientRect();
                        return [b.id, r.width, r.height, r.right]; })"""
    )
    assert sizes
    for btn_id, w, h, right in sizes:
        # WCAG 2.2 SC 2.5.8 (AA) minimum target size is 24x24 CSS px.
        assert w >= 24 and h >= 24, (btn_id, w, h)
        assert right <= width, (btn_id, right)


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
            const out = {bg: cs.backgroundImage, w: tip.getBoundingClientRect().width};
            tip.remove();
            return out;
        }"""
    )
    assert style["bg"].startswith("radial-gradient"), style
    assert style["w"] >= 44, style
