"""The sidebar shell: sizing, keyboard navigation and pane widths.

Above 900px the header is a sidebar next to the page; at 900px and below it
folds into a top bar. These specs pin what the markup alone cannot show:
which box scrolls, who handles the arrow keys, and that the panes fit the
space the sidebar leaves.
"""

from __future__ import annotations

import pytest

from .conftest import goto_after_i18n_init, install_default_stubs
from .test_context_gateway_lists import (
    _CWD_PROJECTS_WITH_NON_CWD_MISSING,
    _CWD_SKILLS_ITEMS,
    _open_skills_list,
    _stub_projects,
    _stub_skills,
)
from .test_l5_btn_danger_contrast import _disable_transitions

pytestmark = pytest.mark.browser

_ACTIVE = "document.querySelector('.tab-btn.active').dataset.tab"
_FOCUSED = "document.activeElement.dataset.tab"
# True once the Settings tab lies inside the box named by ``port``.
_SETTINGS_TAB_IN_VIEW = """port => {
    const r = document.getElementById('tabbtn-settings').getBoundingClientRect();
    const p = document.querySelector(port).getBoundingClientRect();
    return r.width > 0 && r.left >= p.left - 1 && r.right <= p.right + 1
      && r.top >= p.top - 1 && r.bottom <= p.bottom + 1;
}"""
# Contrast of an element's text colour against everything painted behind it,
# with the opacity of the element and its ancestors applied.
_TEXT_CONTRAST = """el => {
    const ctx = Object.assign(document.createElement('canvas'), {width: 1, height: 1})
      .getContext('2d', {willReadFrequently: true});
    const lum = layers => {
      ctx.globalAlpha = 1; ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, 1, 1);
      for (const [colour, alpha] of layers) {
        ctx.globalAlpha = alpha; ctx.fillStyle = colour; ctx.fillRect(0, 0, 1, 1);
      }
      const [r, g, b] = [...ctx.getImageData(0, 0, 1, 1).data].map(v => {
        v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
    const chain = [];
    for (let node = el; node; node = node.parentElement) chain.unshift(node);
    let fade = 1;
    const back = chain.map(node => {
      const s = getComputedStyle(node);
      fade *= Number(s.opacity);
      return [s.backgroundColor, fade];
    });
    const [a, b] = [lum(back), lum([...back, [getComputedStyle(el).color, fade]])]
      .sort((x, y) => y - x);
    return (a + 0.05) / (b + 0.05);
}"""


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


@pytest.mark.parametrize("surface", ["index", "sources", "gateway-detail"])
def test_horizontal_tablists_inside_pages_ignore_vertical_arrows(
    page, mm_web_url: str, surface: str
) -> None:
    if surface == "gateway-detail":
        page.set_viewport_size({"width": 1280, "height": 800})
        install_default_stubs(page)
        _stub_projects(page, _CWD_PROJECTS_WITH_NON_CWD_MISSING)
        _stub_skills(page, _CWD_SKILLS_ITEMS)
        detail = {
            "name": "demo-skill",
            "canonical_path": "/srv/cwd/.memtomem/skills/demo-skill.md",
            "content": "name: demo",
            "mtime_ns": "1700000000000000000",
            "files": [],
        }
        page.route("**/api/context/skills/demo-skill", lambda r: r.fulfill(json=detail))
        page.goto(mm_web_url)
        _open_skills_list(page)
        page.locator("#ctx-skills-list details[data-scope-id='cwd-scope'] .ctx-card").first.click()
        button = "#ctx-skills-detail .ctx-detail-tab"
        page.wait_for_selector(button)
    else:
        _boot(page, mm_web_url)
        page.click(f'.tab-btn[data-tab="{surface}"]')
        button = {"index": '.index-mode-toggle [role="tab"]', "sources": ".sources-vendor-tab"}[
            surface
        ]
    page.focus(button)
    assert _press(page, button, "ArrowDown") is False
    assert _press(page, button, "ArrowUp") is False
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
        # The preference (or the default) applies up to 60% of the layout.
        room = page.evaluate("l => document.querySelector(l).clientWidth", layout)
        default = min(380 if tab == "search" else 420, room * 0.45)
        expected = room * 0.6 if stored else default
        assert abs(ratio * room - expected) <= 1.5, (width, ratio * room, expected)
        if tab == "search":
            page.wait_for_function(
                "() => Math.abs(document.getElementById('results-panel').offsetWidth"
                " - document.getElementById('results-divider').getAttribute('aria-valuenow')) <= 1"
            )
    if stored:
        divider = page.locator(f"{layout} [id$=-divider]").bounding_box()
        page.mouse.move(divider["x"] + 3, divider["y"] + 100)
        page.mouse.down()
        page.mouse.up()
        # A click is not a resize: the wide preference survives a narrow window.
        assert page.evaluate("k => localStorage.getItem(k)", key) == stored


def test_a_stored_width_returns_when_the_window_widens(page, mm_web_url: str) -> None:
    page.add_init_script("localStorage.setItem('memtomem.results_width', '600')")
    _boot(page, mm_web_url, width=901)
    page.click('.tab-btn[data-tab="search"]')
    width = "document.getElementById('results-panel').offsetWidth"
    assert page.evaluate(width) < 600
    page.set_viewport_size({"width": 1600, "height": 800})
    page.wait_for_function(f"() => {width} === 600")


def test_drag_and_keyboard_stop_at_the_layout_limit(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, width=1200)
    page.click('.tab-btn[data-tab="search"]')
    width = "document.getElementById('results-panel').offsetWidth"
    limit = page.evaluate("Math.round(document.querySelector('.results-layout').clientWidth * 0.6)")
    box = page.locator("#results-divider").bounding_box()
    page.mouse.move(box["x"] + 3, box["y"] + 100)
    page.mouse.down()
    page.mouse.move(1190, box["y"] + 100, steps=4)
    page.mouse.up()
    assert abs(page.evaluate(width) - limit) <= 1
    page.locator("#results-divider").press("ArrowRight")
    assert abs(page.evaluate(width) - limit) <= 1
    page.locator("#results-divider").press("ArrowLeft")
    assert abs(page.evaluate(width) - (limit - 24)) <= 1


def test_tab_key_follows_the_screen_in_both_layouts(page, mm_web_url: str) -> None:
    """The top bar shows the tabs last; the sidebar shows them before the utilities."""
    _boot(page, mm_web_url, width=1280)
    for width in (1280, 900, 640, 1280):
        page.set_viewport_size({"width": width, "height": 800})
        order = "horizontal" if width <= 900 else "vertical"
        page.wait_for_function(
            "o => document.querySelector('.tab-nav').getAttribute('aria-orientation') === o",
            arg=order,
        )
        page.evaluate("document.activeElement.blur()")
        page.focus(".skip-link")
        stops = []
        while True:
            page.keyboard.press("Tab")
            stop = page.evaluate(
                """() => {
                    const el = document.activeElement;
                    if (!el.closest('header')) return null;
                    const r = el.getBoundingClientRect();
                    // Controls in one row differ by a few pixels in height.
                    return [Math.round((r.top + r.bottom) / 24), Math.round(r.left), el.id];
                }"""
            )
            if stop is None:
                break
            stops.append(stop)
        assert len(stops) >= 7, (width, stops)
        assert stops == sorted(stops), (width, stops)


@pytest.mark.parametrize("width", [900, 760, 521])
def test_top_bar_drops_the_units_tip(page, mm_web_url: str, width: int) -> None:
    _boot(page, mm_web_url, width=width)
    page.evaluate("document.body.classList.remove('help-hidden')")
    assert not page.locator(".header-info-bar .help-tip").is_visible()


@pytest.mark.parametrize("focus", [True, False])
def test_folding_the_shell_keeps_the_current_tab_in_view(
    page, mm_web_url: str, focus: bool
) -> None:
    """Folding swaps the axis the tab list scrolls along."""
    _boot(page, mm_web_url, width=1280)
    page.click('.tab-btn[data-tab="settings"]')
    if focus:
        page.focus('.tab-btn[data-tab="settings"]')
    for width, height, port in ((390, 800, ".tab-nav"), (1280, 420, ".tab-nav-landmark")):
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_function(_SETTINGS_TAB_IN_VIEW, arg=port, timeout=3_000)
        if focus:
            assert page.evaluate(_FOCUSED) == "settings"


@pytest.mark.parametrize(
    ("start", "end", "port"),
    [
        ((900, 800), (390, 800), ".tab-nav"),
        ((1280, 800), (1280, 420), ".tab-nav-landmark"),
    ],
)
def test_resizing_inside_one_layout_keeps_the_current_tab_in_view(
    page, mm_web_url: str, start: tuple[int, int], end: tuple[int, int], port: str
) -> None:
    """Neither resize crosses 900px, so the layout does not announce a change."""
    _boot(page, mm_web_url, width=start[0], height=start[1])
    page.click('.tab-btn[data-tab="settings"]')
    # Activation scrolls to the tab a frame later. Let that finish at the old
    # size, or it would run after the resize and hide the missing handler.
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    page.set_viewport_size({"width": end[0], "height": end[1]})
    page.wait_for_function(_SETTINGS_TAB_IN_VIEW, arg=port, timeout=3_000)


def test_moving_the_tabs_keeps_keyboard_focus(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, width=901)
    page.focus(".tab-btn.active")
    active = page.evaluate(_ACTIVE)
    page.set_viewport_size({"width": 900, "height": 800})
    page.wait_for_function(
        "() => document.querySelector('.tab-nav').getAttribute('aria-orientation') === 'horizontal'"
    )
    assert page.evaluate(_FOCUSED) == active


@pytest.mark.parametrize("width", [900, 761, 760, 521])
def test_top_bar_keeps_its_logo_while_indexing_a_large_store(
    page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width)
    state = """indexing => {
        document.getElementById('indexing-indicator').hidden = !indexing;
        document.getElementById('stat-chunks').textContent = '128,456 chunks';
        document.getElementById('stat-sources').textContent = '12,345 sources';
        const h1 = document.querySelector('header h1');
        return [h1.scrollWidth <= h1.clientWidth,
                document.getElementById('indexing-indicator').checkVisibility(),
                document.getElementById('stat-chunks').checkVisibility(),
                document.getElementById('stat-sources').checkVisibility()];
    }"""
    # Whether the logo is clipped depends on the platform font; that the counts
    # give up their space does not. Narrow bars never show the counts.
    counts = width > 760
    assert page.evaluate(state, False) == [True, False, counts, counts]
    assert page.evaluate(state, True) == [True, True, False, False]
    assert page.evaluate(state, False) == [True, False, counts, counts]


@pytest.mark.parametrize("lang", ["en", "ko"])
@pytest.mark.parametrize("width", [520, 390, 320])
def test_phones_show_the_indexing_label_on_its_own_row(
    page, mm_web_url: str, width: int, lang: str
) -> None:
    _boot(page, mm_web_url, width=width, lang=lang)
    state = """indexing => {
        const pill = document.getElementById('indexing-indicator');
        pill.hidden = !indexing;
        document.getElementById('stat-chunks').textContent = '128,456 chunks';
        const box = s => document.querySelector(s).getBoundingClientRect();
        const p = pill.getBoundingClientRect();
        return {shown: pill.checkVisibility(),
                counts: document.getElementById('stat-chunks').checkVisibility(),
                logo: box('header h1').width,
                nav: box('.tab-nav').top,
                inside: p.left >= 0 && p.right <= innerWidth
                  && p.top >= box('.header-actions').bottom && p.bottom <= box('.tab-nav').top,
                sideways: document.documentElement.scrollWidth > innerWidth};
    }"""
    idle = page.evaluate(state, False)
    busy = page.evaluate(state, True)
    assert (idle["shown"], idle["counts"], idle["sideways"]) == (False, False, False)
    assert (busy["shown"], busy["counts"], busy["sideways"]) == (True, False, False)
    assert busy["inside"], "between the controls and the tabs"
    assert busy["logo"] == idle["logo"]
    assert (
        page.locator("header").evaluate(
            "h => h.querySelector('.header-actions').getBoundingClientRect().bottom"
        )
        == idle["nav"]
    ), "no empty row while idle"
    assert page.evaluate(state, False) == idle


def test_source_vendor_tabs_fit_a_narrow_pane(page, mm_web_url: str) -> None:
    """Large counts make one row wider than the pane just above the breakpoint."""
    _boot(page, mm_web_url, width=901)
    page.click('.tab-btn[data-tab="sources"]')
    # A fixed badge width, because the source list loads late and rewrites the
    # counts, and because the text width depends on the platform font.
    page.add_style_tag(
        content=".sources-vendor-tab-count { display: inline-block !important; width: 60px; }"
    )
    seen = page.evaluate(
        """() => {
            const row = document.querySelector('.sources-vendor-tabs');
            const box = row.getBoundingClientRect();
            const tabs = [...row.children].map(t => t.getBoundingClientRect());
            return {tooWideForOneLine: tabs.reduce((sum, t) => sum + t.width, 0) > box.width,
                    inside: tabs.map(t => t.left >= box.left && t.right <= box.right
                                       && t.top >= box.top && t.bottom <= box.bottom)};
        }"""
    )
    assert seen == {"tooWideForOneLine": True, "inside": [True, True, True]}


def test_units_tip_stays_inside_the_sidebar_when_counts_wrap(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    edges = page.evaluate(
        """() => {
            document.getElementById('stat-chunks').textContent = '12,128,456 chunks';
            document.getElementById('stat-sources').textContent = '1,212,345 sources';
            const tip = document.querySelector('.header-info-bar .help-tip');
            const s = getComputedStyle(tip, '::after');
            const block = document.querySelector('.header-info-bar').getBoundingClientRect();
            const left = block.left + parseFloat(s.left);
            return [left, left + parseFloat(s.width), document.querySelector('header').offsetWidth];
        }"""
    )
    assert edges[0] >= 0 and edges[1] <= edges[2], edges


def _outline(page, selector: str) -> dict:
    return page.locator(selector).first.evaluate(
        "el => { const s = getComputedStyle(el);"
        " return {matches: el.matches(':focus-visible'), style: s.outlineStyle,"
        " width: s.outlineWidth, offset: s.outlineOffset, shadow: s.boxShadow}; }"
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


@pytest.mark.parametrize(("width", "thin"), [(1280, "width"), (900, "height")])
def test_selected_tab_is_marked_without_relying_on_tint(
    page, mm_web_url: str, width: int, thin: str
) -> None:
    """Forced colors flattens tints, so selection keeps a shape of its own."""
    page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url, width=width)
    bar = """tab => {
        const s = getComputedStyle(document.querySelector(`.tab-btn[data-tab="${tab}"]`), '::after');
        return s.content === 'none' ? null : {
            width: parseFloat(s.width), height: parseFloat(s.height), color: s.backgroundColor,
            shown: s.display !== 'none' && s.visibility === 'visible' && s.opacity === '1'};
    }"""
    page.click('.tab-btn[data-tab="home"]')
    selected = page.evaluate(bar, "home")
    length = "height" if thin == "width" else "width"
    assert selected and selected["shown"], selected
    assert selected[thin] == 2 and selected[length] >= 12, selected
    # The marker sits on the tab, whose own background is transparent or a
    # system colour, over the bar and the page.
    behind = page.evaluate(
        """() => ['.tab-btn[data-tab="home"]', '.app-sidebar', 'body'].map(
            s => getComputedStyle(document.querySelector(s)).backgroundColor)"""
    )
    assert selected["color"] not in behind
    assert page.evaluate(bar, "search") is None

    # Focus looks different from selection, on a tab that is not selected.
    page.keyboard.press("Tab")
    page.focus('.tab-btn[data-tab="search"]')
    assert page.evaluate(_ACTIVE) == "home"
    focused = _outline(page, '.tab-btn[data-tab="search"]')
    assert focused["matches"] and focused["style"] == "solid" and focused["width"] == "2px"
    assert _outline(page, '.tab-btn[data-tab="home"]')["style"] == "none"


def test_palette_input_shows_focus_inside_its_clipping_box(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.keyboard.press("ControlOrMeta+k")
    page.wait_for_selector("#cmd-palette:not([hidden])")
    seen = _outline(page, ".cmd-input")
    assert seen["matches"] and seen["style"] == "solid" and seen["width"] == "2px", seen
    assert seen["offset"] == "-2px"


@pytest.mark.parametrize(
    ("cls", "clip"), [("source-category-nav-btn active", False), ("ctx-overview-stat-nav", True)]
)
def test_rendered_buttons_keep_a_focus_outline(page, mm_web_url: str, cls: str, clip: bool) -> None:
    """Both are built by scripts from server data, so a probe stands in for them."""
    _boot(page, mm_web_url)
    page.click('.tab-btn[data-tab="home"]')
    page.keyboard.press("Tab")
    page.evaluate(
        """cls => { const b = document.createElement('button'); b.id = 'probe';
            b.className = cls; b.textContent = 'probe';
            document.querySelector('.home-layout').prepend(b); b.focus(); }""",
        cls,
    )
    seen = _outline(page, "#probe")
    assert seen["matches"] and seen["style"] == "solid" and seen["width"] == "2px", seen
    if clip:
        assert seen["offset"] == "-2px", "its tile clips anything outside the button"


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_result_labels_are_readable_on_a_selected_row(page, mm_web_url: str, theme: str) -> None:
    """The first result is selected on its own, which darkens what is behind them."""
    _boot(page, mm_web_url)
    _disable_transitions(page)
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
    ratios = page.evaluate(
        """() => {
            const row = document.createElement('div');
            row.className = 'result-item selected';
            document.body.append(row);
            const ctx = Object.assign(document.createElement('canvas'), {width: 1, height: 1})
              .getContext('2d', {willReadFrequently: true});
            const lum = layers => {
              for (const [colour, alpha] of layers) {
                ctx.globalAlpha = alpha; ctx.fillStyle = colour; ctx.fillRect(0, 0, 1, 1);
              }
              const [r, g, b] = [...ctx.getImageData(0, 0, 1, 1).data].map(v => {
                v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
              return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
            const bg = el => getComputedStyle(el).backgroundColor;
            return Object.fromEntries([
              'badge badge-validity badge-validity--expired', 'badge badge-ns', 'badge badge-gray',
              'badge badge-tier badge-tier--user', 'badge badge-tier badge-tier--project_shared',
              'badge badge-tier badge-tier--project_local', 'result-tag-chip', 'result-item-meta',
            ].map(cls => {
              const el = document.createElement('span');
              el.className = cls;
              row.append(el);
              const s = getComputedStyle(el), fade = Number(s.opacity);
              const back = [[bg(document.body), 1], [bg(row), 1], [s.backgroundColor, fade]];
              const [a, b] = [lum(back), lum([...back, [s.color, fade]])].sort((x, y) => y - x);
              return [cls, Math.round((a + 0.05) / (b + 0.05) * 100) / 100];
            }));
        }"""
    )
    assert {cls: r for cls, r in ratios.items() if r < 4.5} == {}


def test_buttons_do_not_fade_on_hover_or_press(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.click('.tab-btn[data-tab="home"]')
    opacity = "getComputedStyle(document.getElementById('home-search-go')).opacity"
    page.hover("#home-search-go")
    assert page.evaluate(opacity) == "1"
    page.mouse.down()
    assert page.evaluate(opacity) == "1"


def test_settings_menu_is_one_scrolling_row_on_phones(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, width=520)
    page.click('.tab-btn[data-tab="settings"]')
    menu = page.evaluate(
        """() => {
            const nav = document.querySelector('#tab-settings .settings-nav');
            const s = getComputedStyle(nav);
            const shown = [...nav.querySelectorAll('.settings-nav-btn')].filter(b => b.checkVisibility());
            return {dir: s.flexDirection, x: s.overflowX, max: s.maxHeight, width: nav.offsetWidth,
                    collapsed: shown.filter(b => b.classList.contains('collapsed-member')).length,
                    rows: new Set(shown.map(b => Math.round(b.getBoundingClientRect().top))).size};
        }"""
    )
    assert menu["dir"] == "row" and menu["x"] == "auto" and menu["max"] == "none", menu
    assert menu["width"] == 520 and menu["rows"] == 1 and menu["collapsed"] > 0, menu


@pytest.mark.parametrize(("motion", "behavior"), [("reduce", "auto"), ("no-preference", "smooth")])
def test_tab_activation_scroll_honours_reduced_motion(
    page, mm_web_url: str, motion: str, behavior: str
) -> None:
    page.emulate_media(reduced_motion=motion)
    _boot(page, mm_web_url, width=390)
    in_view = """() => {
        const r = document.getElementById('tabbtn-tags').getBoundingClientRect();
        return r.left >= 0 && r.right <= innerWidth;
    }"""
    assert not page.evaluate(in_view)
    page.evaluate(
        """() => {
            const tab = document.getElementById('tabbtn-tags'), scroll = tab.scrollIntoView;
            window.__behaviors = [];
            tab.scrollIntoView = function (o) {
                window.__behaviors.push(o.behavior);
                return scroll.call(this, o);
            };
            activateTab('tags');
        }"""
    )
    page.wait_for_function(in_view)
    assert page.evaluate("window.__behaviors") == [behavior]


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
    _disable_transitions(page)
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
    page.click('.tab-btn[data-tab="home"]')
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


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_indexing_indicator_pulses_without_fading_its_label(
    page, mm_web_url: str, theme: str
) -> None:
    _boot(page, mm_web_url)
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
    label = page.locator("#indexing-indicator")
    label.evaluate("el => { el.hidden = false; }")
    seen = label.evaluate(
        """el => ({
            label: getComputedStyle(el).animationName,
            dot: getComputedStyle(el, '::before').animationName,
            running: el.getAnimations().length,
        })"""
    )
    assert seen == {"label": "none", "dot": "indexing-pulse", "running": 0}
    assert label.evaluate(_TEXT_CONTRAST) >= 4.5
    page.emulate_media(reduced_motion="reduce")
    assert label.evaluate("el => getComputedStyle(el, '::before').animationName") == "none"


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_help_button_keeps_its_contrast_with_hints_off(page, mm_web_url: str, theme: str) -> None:
    """The icon is drawn in the text colour, and the button still works when off."""
    _boot(page, mm_web_url)
    _disable_transitions(page)
    page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
    button = page.locator("#help-toggle")
    struck = """el => {
        const s = getComputedStyle(el, '::after');
        return s.content !== 'none' && parseFloat(s.borderTopWidth) === 2 && parseFloat(s.width) > 16;
    }"""
    assert button.get_attribute("aria-pressed") == "true"
    assert not button.evaluate(struck)
    button.click()
    page.mouse.move(640, 400)  # hover has its own colour
    assert button.get_attribute("aria-pressed") == "false"
    assert button.evaluate("el => getComputedStyle(el).opacity") == "1"
    assert button.evaluate(_TEXT_CONTRAST) >= 3
    assert button.evaluate(struck), "off must not look the same as on"


def test_help_button_follows_the_hints_when_the_choice_cannot_be_saved(
    page, mm_web_url: str
) -> None:
    _boot(page, mm_web_url)
    page.evaluate(
        """() => { Storage.prototype.setItem = () => {
            throw new DOMException('full', 'QuotaExceededError'); }; }"""
    )
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    state = """() => [document.body.classList.contains('help-hidden'),
                      document.getElementById('help-toggle').getAttribute('aria-pressed')]"""
    page.click("#help-toggle")
    assert page.evaluate(state) == [True, "false"]
    page.keyboard.press("h")
    assert page.evaluate(state) == [False, "true"]
    assert errors == []


def test_a_dismissed_hint_stays_away_when_that_cannot_be_saved(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.click('.tab-btn[data-tab="search"]')
    page.evaluate(
        """() => { Storage.prototype.setItem = () => {
            throw new DOMException('full', 'QuotaExceededError'); }; }"""
    )
    hint = page.locator("#help-search")
    assert hint.is_visible()
    hint.locator("button").click()
    assert not hint.is_visible()
    page.click("#help-toggle")
    page.click("#help-toggle")
    assert not hint.is_visible()


def test_the_page_starts_when_storage_cannot_be_read(page, mm_web_url: str) -> None:
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(
        "Storage.prototype.getItem = () => { throw new DOMException('no', 'SecurityError'); };"
    )
    _boot(page, mm_web_url)
    page.wait_for_selector("html[data-booted='true']", state="attached", timeout=5000)
    assert errors == []
