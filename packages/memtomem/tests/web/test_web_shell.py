"""The sidebar shell: sizing, keyboard navigation and pane widths.

Above 900px the header is a sidebar next to the page; at 900px and below it
folds into a top bar. These specs pin what the markup alone cannot show:
which box scrolls, who handles the arrow keys, and that the panes fit the
space the sidebar leaves.
"""

from __future__ import annotations

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

_ACTIVE = "document.querySelector('.tab-btn.active').dataset.tab"
_FOCUSED = "document.activeElement.dataset.tab"


def _boot(page, url: str, width: int = 1280, height: int = 800, lang: str = "en") -> None:
    page.set_viewport_size({"width": width, "height": height})
    install_default_stubs(page)
    goto_after_i18n_init(page, url, lang=lang)


def _orientation(page) -> str:
    return page.locator(".tab-nav").get_attribute("aria-orientation")


def _press(page, selector: str, key: str) -> bool:
    """Dispatch ``key`` on ``selector``; True when a handler consumed it."""
    return page.evaluate(
        """([sel, key]) => !document.querySelector(sel).dispatchEvent(
            new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true}))""",
        [selector, key],
    )


def test_vertical_arrows_walk_the_sidebar_and_wrap(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    assert _orientation(page) == "vertical"
    page.click('.tab-btn[data-tab="home"]')
    page.focus('.tab-btn[data-tab="home"]')
    page.keyboard.press("ArrowDown")
    assert page.evaluate(_ACTIVE) == page.evaluate(_FOCUSED) == "search"
    page.keyboard.press("ArrowUp")
    page.keyboard.press("ArrowUp")
    assert page.evaluate(_ACTIVE) == page.evaluate(_FOCUSED) == "settings"
    page.keyboard.press("ArrowDown")
    assert page.evaluate(_ACTIVE) == "home"


def test_vertical_arrows_skip_tabs_hidden_in_simple_mode(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.evaluate("_setAppSimple(true)")
    page.click('.tab-btn[data-tab="index"]')
    page.focus('.tab-btn[data-tab="index"]')
    page.keyboard.press("ArrowDown")
    assert page.evaluate(_ACTIVE) == "settings"


def test_top_bar_leaves_vertical_arrows_alone(page, mm_web_url: str) -> None:
    """Orientation follows a live resize, and so does who owns Up/Down."""
    _boot(page, mm_web_url, width=901)
    tab = ".tab-btn.active"
    for width, orientation in ((900, "horizontal"), (901, "vertical"), (900, "horizontal")):
        page.set_viewport_size({"width": width, "height": 800})
        page.wait_for_function(
            "o => document.querySelector('.tab-nav').getAttribute('aria-orientation') === o",
            arg=orientation,
        )
        page.focus(tab)
        assert _press(page, tab, "ArrowDown") is (orientation == "vertical")
        assert _press(page, tab, "ArrowRight") is True


def test_horizontal_tablists_inside_pages_ignore_vertical_arrows(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.click('.tab-btn[data-tab="index"]')
    button = '.index-mode-toggle [role="tab"]'
    page.focus(button)
    assert _press(page, button, "ArrowDown") is False
    assert _press(page, button, "ArrowRight") is True


@pytest.mark.parametrize("width", [1280, 900])
def test_panels_scroll_inside_the_shell_with_banners_shown(
    page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width, height=600)
    page.evaluate(
        "() => ['embedding-mismatch-banner', 'dev-mode-banner', 'model-readiness-banner']"
        ".forEach(id => { document.getElementById(id).hidden = false; })"
    )
    page.click('.tab-btn[data-tab="home"]')
    # Chromium reports a stale document height for a frame after the switch.
    page.wait_for_function("() => document.documentElement.scrollHeight === innerHeight")
    box = page.evaluate(
        """() => {
            const home = document.querySelector('.home-layout');
            const root = document.documentElement;
            home.scrollTop = 99999;
            root.scrollTop = 300;
            return {bottom: document.getElementById('tab-home').getBoundingClientRect().bottom,
                    panel: home.scrollTop, page: root.scrollTop};
        }"""
    )
    assert box["bottom"] == 600, box
    assert box["panel"] > 0, box
    assert box["page"] == 0, box


@pytest.mark.parametrize("lang", ["en", "ko"])
def test_short_window_keeps_every_sidebar_control_reachable(
    page, mm_web_url: str, lang: str
) -> None:
    """The tab list gives up the height, not the controls below it."""
    _boot(page, mm_web_url, width=901, height=420, lang=lang)
    boxes = page.evaluate(
        """() => [...document.querySelectorAll('header button:not(.tab-btn)')].map(b => {
            const r = b.getBoundingClientRect();
            return [b.id, r.left, r.right, r.bottom, b.scrollWidth <= b.clientWidth];
        })"""
    )
    assert len(boxes) == 6
    sidebar_right = page.evaluate("document.querySelector('header').getBoundingClientRect().right")
    for name, left, right, bottom, fits in boxes:
        assert left >= 0 and right <= sidebar_right and bottom <= 420, name
        assert fits, f"{name}: its label is cut off"
    nav = page.locator(".tab-nav-landmark")
    assert nav.evaluate("el => el.scrollHeight > el.clientHeight")
    page.evaluate("activateTab('settings')")
    page.wait_for_function(
        """() => {
            const n = document.querySelector('.tab-nav-landmark').getBoundingClientRect();
            const b = document.getElementById('tabbtn-settings').getBoundingClientRect();
            return b.top >= n.top - 1 && b.bottom <= n.bottom + 1;
        }"""
    )


@pytest.mark.parametrize("stored", [None, "5000"])
@pytest.mark.parametrize(
    ("tab", "layout", "pane", "key"),
    [
        ("search", ".results-layout", "#results-panel", "memtomem.results_width"),
        ("sources", ".sources-layout", ".sources-sidebar", "memtomem.sources_width"),
    ],
)
def test_panes_leave_room_for_the_detail_side(
    page, mm_web_url: str, tab: str, layout: str, pane: str, key: str, stored: str | None
) -> None:
    if stored:
        page.add_init_script(
            f"if (!localStorage.getItem('{key}')) localStorage.setItem('{key}', '{stored}')"
        )
    _boot(page, mm_web_url, width=1600)
    page.click(f'.tab-btn[data-tab="{tab}"]')
    for width in (1600, 901, 900, 901):
        page.set_viewport_size({"width": width, "height": 800})
        page.wait_for_function("w => innerWidth === w", arg=width)
        ratio = page.evaluate(
            "([l, p]) => document.querySelector(p).offsetWidth"
            " / document.querySelector(l).clientWidth",
            [layout, pane],
        )
        assert ratio <= 0.605, (width, ratio)
    if stored:
        divider = page.locator(f"{layout} [id$=-divider]").bounding_box()
        page.mouse.move(divider["x"] + 3, divider["y"] + 100)
        page.mouse.down()
        page.mouse.up()
        # A click is not a resize: the wide preference survives a narrow window.
        assert page.evaluate("k => localStorage.getItem(k)", key) == stored


def _outline(page, selector: str) -> dict:
    return page.locator(selector).first.evaluate(
        "el => { const s = getComputedStyle(el);"
        " return {matches: el.matches(':focus-visible'), style: s.outlineStyle,"
        " width: s.outlineWidth, shadow: s.boxShadow}; }"
    )


@pytest.mark.parametrize(
    ("tab", "selector"),
    [
        ("home", "#home-search-input"),
        ("home", "#home-orientation-search"),
        ("home", ".tab-btn.active"),
        ("home", "#header-sys-info"),
        ("search", "#search-input"),
        ("search", "#filter-toggle"),
        ("timeline", "#tab-timeline select"),
        ("timeline", ".tl-view-btn"),
        ("index", "#add-content"),
    ],
)
def test_keyboard_focus_is_a_two_pixel_outline(
    page, mm_web_url: str, tab: str, selector: str
) -> None:
    _boot(page, mm_web_url)
    page.click(f'.tab-btn[data-tab="{tab}"]')
    page.keyboard.press("Tab")  # keyboard modality
    page.locator(selector).first.focus()
    seen = _outline(page, selector)
    assert seen["matches"] and seen["style"] == "solid" and seen["width"] == "2px", seen
    assert seen["shadow"] == "none", seen


def test_selected_tab_is_marked_without_relying_on_tint(page, mm_web_url: str) -> None:
    """Forced colors flattens tints, so selection keeps a shape of its own."""
    page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url)
    bar = """tab => {
        const s = getComputedStyle(document.querySelector(`.tab-btn[data-tab="${tab}"]`), '::after');
        return s.content === 'none' ? null : [s.width, s.backgroundColor];
    }"""
    page.click('.tab-btn[data-tab="home"]')
    selected = page.evaluate(bar, "home")
    assert selected and selected[0] == "2px"
    canvas = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert selected[1] != canvas
    assert page.evaluate(bar, "search") is None


@pytest.mark.parametrize(("motion", "behavior"), [("reduce", "auto"), ("no-preference", "smooth")])
def test_tab_activation_scroll_honours_reduced_motion(
    page, mm_web_url: str, motion: str, behavior: str
) -> None:
    page.emulate_media(reduced_motion=motion)
    _boot(page, mm_web_url)
    page.evaluate(
        "() => { window.__b = []; Element.prototype.scrollIntoView ="
        " function (o) { window.__b.push(o.behavior); }; activateTab('tags'); }"
    )
    page.wait_for_function("() => window.__b.length > 0")
    assert page.evaluate("window.__b[0]") == behavior


@pytest.mark.parametrize("lang", ["en", "ko"])
def test_tab_icons_survive_translation(page, mm_web_url: str, lang: str) -> None:
    _boot(page, mm_web_url, lang=lang)
    masks = page.evaluate(
        "() => [...document.querySelectorAll('.tab-btn')]"
        ".map(b => getComputedStyle(b, '::before').maskImage)"
    )
    assert len(set(masks)) == 8 and all(m.startswith('url("data:image/svg') for m in masks)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_primary_button_renders_with_readable_contrast(page, mm_web_url: str, theme: str) -> None:
    _boot(page, mm_web_url)
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
    page.click('.tab-btn[data-tab="home"]')
    page.wait_for_timeout(200)  # let the colour transition finish
    ratio = page.evaluate(
        """() => {
            const s = getComputedStyle(document.getElementById('home-search-go'));
            const lum = c => {
              const [r, g, b] = c.match(/[\\d.]+/g).slice(0, 3).map(v => {
                v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
              return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
            const [a, b] = [lum(s.color), lum(s.backgroundColor)].sort((x, y) => y - x);
            return (a + 0.05) / (b + 0.05);
        }"""
    )
    assert ratio >= 4.5
