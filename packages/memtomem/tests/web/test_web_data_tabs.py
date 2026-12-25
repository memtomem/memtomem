"""Sources, Index, Tags and Timeline: the shared look, measured in a browser.

The four data tabs share one segmented control and one kind of row. These
specs read computed styles and boxes, because what they pin is not visible in
the markup: which state paints which token, that selecting moves no box, and
which element scrolls.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs
from .test_l5_btn_danger_contrast import _disable_transitions

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
TRANSPARENT = "rgba(0, 0, 0, 0)"
LONG_TAG = "a-tag-name-that-is-far-too-long-to-fit-on-one-line-of-a-narrow-phone-screen-9000"
SYSTEM_TAG = "from-claude-code"

# id, tab, selector to click first (or None), track, item, class of the selected item
SEGMENTS = [
    ("sources-sort", "sources", None, ".sources-sort-row", ".sources-sort-btn", "active"),
    ("view-mode", "sources", ".source-item", ".view-mode-toggle", ".view-mode-btn", "active"),
    ("index-mode", "index", None, ".index-mode-toggle", ".btn-ghost", "btn-active"),
    ("compose-mode", "index", None, ".compose-mode-toggle", ".btn-ghost", "btn-active"),
    ("tags-view", "tags", None, ".tags-view-toggle", ".btn-ghost", "btn-active"),
    ("tags-sort", "tags", None, ".tags-sort-seg", ".tags-sort-btn", "btn-active"),
    ("timeline-view", "timeline", None, ".tl-view-toggle", ".tl-view-btn", "tl-view-active"),
]
SEGMENT_IDS = [case[0] for case in SEGMENTS]


def _chunk(index: int, *, name: str, created: str, content: str = "") -> dict[str, object]:
    return {
        "id": f"a1b2c3d4-0000-4000-8000-{index:012d}",
        "content": content or f"Body of chunk {index}.",
        "source_file": f"{MEMORY_DIR}/{name}",
        "chunk_type": "markdown_section",
        "start_line": 1,
        "end_line": 3,
        "heading_hierarchy": [],
        "tags": ["alpha"],
        "namespace": "default",
        "created_at": created,
        "updated_at": created,
    }


CHUNKS = [
    _chunk(1, name="first.md", created="2026-12-20T03:00:00Z"),
    _chunk(2, name="second.md", created="2026-12-22T03:00:00Z"),
]


def _boot(page: Page, url: str, *, width: int = 1280, height: int = 800, theme: str = "light"):
    """Open the app with two files of one chunk each, three tags and a timeline."""
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(f"try {{ localStorage.setItem('m2m-theme', '{theme}'); }} catch (e) {{}}")
    install_default_stubs(page)
    directory = {
        "path": MEMORY_DIR,
        "provider": "user",
        "category": "user",
        "exists": True,
        "chunk_count": 2,
        "file_count": 2,
        "source_file_count": 2,
    }
    sources = [
        {"path": chunk["source_file"], "memory_dir": MEMORY_DIR, "chunk_count": 1}
        for chunk in CHUNKS
    ]
    tags = [
        {"tag": "alpha", "count": 5},
        {"tag": LONG_TAG, "count": 2},
        {"tag": SYSTEM_TAG, "count": 1},
    ]

    def listing(route, request) -> None:
        rows = [
            chunk for chunk in CHUNKS if str(chunk["source_file"]).rsplit("/", 1)[1] in request.url
        ]
        route.fulfill(json={"chunks": rows, "total": len(rows)})

    page.route("**/api/memory-dirs/status", lambda route: route.fulfill(json={"dirs": [directory]}))
    page.route(
        "**/api/sources?limit=10000",
        lambda route: route.fulfill(json={"sources": sources, "total": len(sources)}),
    )
    page.route("**/api/chunks?source=**", listing)
    page.route("**/api/tags", lambda route: route.fulfill(json={"tags": tags, "total": len(tags)}))
    page.route(
        "**/api/timeline?**",
        lambda route: route.fulfill(json={"chunks": CHUNKS, "has_more": False}),
    )
    goto_after_i18n_init(page, url, lang="en")
    _disable_transitions(page)


def _open(page: Page, tab: str, first_click: str | None = None) -> None:
    page.click(f'.tab-btn[data-tab="{tab}"]')
    if tab == "sources":
        expect(page.locator(".source-item")).to_have_count(2)
    elif tab == "tags":
        expect(page.locator(".tag-cloud-item").first).to_be_visible()
    elif tab == "timeline":
        page.click("#tl-load-btn")
        expect(page.locator(".timeline-item")).to_have_count(2)
    if first_click:
        page.locator(first_click).first.click()


def _park_pointer(page: Page) -> None:
    """Move the pointer to a corner, so nothing under test is hovered."""
    size = page.viewport_size
    page.mouse.move(size["width"] - 2, size["height"] - 2)


def _token(page: Page, name: str, prop: str = "background-color") -> str:
    """The computed value a custom property gives ``prop`` on a fresh element."""
    return page.evaluate(
        """([name, prop]) => {
          const probe = document.createElement('div');
          probe.style.cssText = `position:fixed;forced-color-adjust:none;${prop}:${name}`;
          document.body.appendChild(probe);
          const value = getComputedStyle(probe).getPropertyValue(prop);
          probe.remove();
          return value;
        }""",
        [name if not name.startswith("--") else f"var({name})", prop],
    )


def _items(page: Page, track: str, item: str, selected: str) -> list[dict[str, object]]:
    # Some tracks are built after a fetch (the Chunks/Document one).
    page.locator(f"{track} {item}").first.wait_for(state="visible")
    rows = page.evaluate(
        """([track, item, selected]) => [...document.querySelectorAll(`${track} ${item}`)]
          .filter(el => el.getClientRects().length)
          .map(el => {
            const cs = getComputedStyle(el), box = el.getBoundingClientRect();
            return {
              selected: el.classList.contains(selected),
              background: cs.backgroundColor, color: cs.color,
              border: [cs.borderTopWidth, cs.borderTopStyle, cs.borderTopColor],
              shadow: cs.boxShadow,
              outline: [cs.outlineStyle, cs.outlineWidth, cs.outlineOffset],
              box: [box.x, box.y, box.width, box.height],
            };
          })""",
        [track, item, selected],
    )
    assert len(rows) >= 2, (track, item, rows)
    return rows


@pytest.mark.parametrize(
    ("tab", "first_click", "track", "item", "selected"),
    [case[1:] for case in SEGMENTS],
    ids=SEGMENT_IDS,
)
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_segment_paints_the_selected_item_as_a_raised_bordered_one(
    page: Page,
    mm_web_url: str,
    theme: str,
    tab: str,
    first_click: str | None,
    track: str,
    item: str,
    selected: str,
) -> None:
    _boot(page, mm_web_url, theme=theme)
    _open(page, tab, first_click)
    _park_pointer(page)
    on = {
        "background": _token(page, "--surface-raised"),
        "color": _token(page, "--text"),
        "border": ["1px", "solid", _token(page, "--border-strong")],
    }
    off = {
        "background": TRANSPARENT,
        "color": _token(page, "--muted"),
        "border": ["1px", "solid", TRANSPARENT],
    }

    def painted(row: dict[str, object]) -> dict[str, object]:
        return {key: row[key] for key in on}

    before = _items(page, track, item, selected)
    assert [row["selected"] for row in before].count(True) == 1, before
    for row in before:
        assert painted(row) == (on if row["selected"] else off), row
        assert row["shadow"] == "none", row

    target = next(i for i, row in enumerate(before) if not row["selected"])
    button = page.locator(f"{track} {item}").nth(target)
    button.hover()
    hovered = _items(page, track, item, selected)[target]
    assert painted(hovered) == {**off, "color": on["color"]}, hovered

    button.click()
    _park_pointer(page)
    after = _items(page, track, item, selected)
    assert [i for i, row in enumerate(after) if row["selected"]] == [target], after
    for row in after:
        assert painted(row) == (on if row["selected"] else off), row
    assert [row["box"] for row in after] == [row["box"] for row in before]


@pytest.mark.parametrize(
    ("tab", "first_click", "track", "item", "selected"),
    [case[1:] for case in SEGMENTS],
    ids=SEGMENT_IDS,
)
def test_segment_selection_survives_forced_colors_without_moving_an_item(
    page: Page,
    mm_web_url: str,
    tab: str,
    first_click: str | None,
    track: str,
    item: str,
    selected: str,
) -> None:
    page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url)
    assert page.evaluate("matchMedia('(forced-colors: active)').matches")
    _open(page, tab, first_click)
    _park_pointer(page)
    highlight = _token(page, "Highlight")

    before = _items(page, track, item, selected)
    for row in before:
        assert (row["background"] == highlight) == row["selected"], (row, highlight)
    target = next(i for i, row in enumerate(before) if not row["selected"])
    page.locator(f"{track} {item}").nth(target).click()
    _park_pointer(page)
    after = _items(page, track, item, selected)
    assert [i for i, row in enumerate(after) if row["background"] == highlight] == [target], after
    assert [row["box"] for row in after] == [row["box"] for row in before]

    # The ring on the highlighted item is a system colour too, not the accent.
    page.keyboard.press("Tab")
    page.locator(f"{track} {item}").nth(target).focus()
    ring = (
        page.locator(f"{track} {item}")
        .nth(target)
        .evaluate(
            "el => { const cs = getComputedStyle(el); return [cs.outlineStyle, cs.outlineColor]; }"
        )
    )
    assert ring == ["solid", _token(page, "HighlightText", "color")], ring


@pytest.mark.parametrize(
    ("width", "height"), [(520, 44), (521, 44), (760, 44), (761, 28), (1280, 28)]
)
def test_segment_items_are_touch_sized_only_on_narrow_screens(
    page: Page, mm_web_url: str, width: int, height: int
) -> None:
    _boot(page, mm_web_url, width=width)
    seen: dict[str, list[float]] = {}
    for name, tab, first_click, track, item, selected in SEGMENTS:
        _open(page, tab, first_click)
        seen[name] = [row["box"][3] for row in _items(page, track, item, selected)]
    if height == 28:
        assert all(h == 28 for heights in seen.values() for h in heights), seen
    else:
        assert all(h >= 44 for heights in seen.values() for h in heights), seen


@pytest.mark.parametrize(
    ("tab", "first_click", "track", "item", "selected"),
    [case[1:] for case in SEGMENTS],
    ids=SEGMENT_IDS,
)
def test_segment_focus_ring_is_inside_the_item_and_leaves_the_selection(
    page: Page,
    mm_web_url: str,
    tab: str,
    first_click: str | None,
    track: str,
    item: str,
    selected: str,
) -> None:
    _boot(page, mm_web_url)
    _open(page, tab, first_click)
    _park_pointer(page)
    page.keyboard.press("Tab")  # keyboard modality, so :focus-visible applies
    page.locator(f"{track} {item}.{selected}").focus()
    row = next(row for row in _items(page, track, item, selected) if row["selected"])
    assert row["outline"] == ["solid", "2px", "-2px"], row
    assert row["shadow"] == "none", row
    assert row["background"] == _token(page, "--surface-raised"), row
    assert row["border"] == ["1px", "solid", _token(page, "--border-strong")], row


def test_tags_system_switch_sits_outside_the_sort_track(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "tags")
    switch = page.locator("#tags-hide-system-btn")
    expect(switch).to_be_visible()
    expect(page.locator(".tags-sort-seg .tags-sort-btn.btn-active")).to_have_count(1)
    expect(switch).to_have_class("btn-ghost btn-xs tags-system-toggle btn-active")
    assert not switch.evaluate("el => document.querySelector('.tags-sort-seg').contains(el)")
    track = page.locator(".tags-sort-seg").bounding_box()
    box = switch.bounding_box()
    assert box["x"] >= track["x"] + track["width"] or box["y"] >= track["y"] + track["height"], (
        track,
        box,
    )


def _pane(page: Page, selector: str) -> dict[str, object]:
    return page.evaluate(
        """sel => {
          const el = document.querySelector(sel), box = el.getBoundingClientRect();
          const cs = getComputedStyle(el);
          return {shown: el.getClientRects().length > 0, top: box.top, bottom: box.bottom,
                  overflowY: cs.overflowY, scrolls: el.scrollHeight > el.clientHeight};
        }""",
        selector,
    )


@pytest.mark.parametrize("width", [521, 640, 760])
def test_sources_shows_one_full_height_pane_up_to_760px(
    page: Page, mm_web_url: str, width: int
) -> None:
    """The list is the only pane shown here, so it is not capped at 280px (#4432)."""
    _boot(page, mm_web_url, width=width, height=900)
    _open(page, "sources")
    panel = _pane(page, "#tab-sources")
    sidebar = _pane(page, ".sources-sidebar")
    assert sidebar["shown"] and not _pane(page, ".chunks-browser")["shown"]
    assert sidebar["bottom"] == pytest.approx(panel["bottom"], abs=1), (sidebar, panel)
    assert sidebar["bottom"] - sidebar["top"] > 600, sidebar
    assert _pane(page, "#sources-list")["overflowY"] == "auto"
    for box in ("#tab-sources", ".sources-layout"):
        assert _pane(page, box)["overflowY"] == "hidden", box

    page.locator(".source-item").first.click()
    expect(page.locator(".chunks-browser")).to_be_visible()
    detail = _pane(page, ".chunks-browser")
    assert not _pane(page, ".sources-sidebar")["shown"]
    assert detail["bottom"] == pytest.approx(panel["bottom"], abs=1), (detail, panel)
    back = page.locator(".sources-mobile-back")
    expect(back).to_be_in_viewport()
    back.click()
    expect(page.locator(".sources-sidebar")).to_be_visible()
    assert not _pane(page, ".chunks-browser")["shown"]


@pytest.mark.parametrize("width", [761, 768])
def test_sources_keeps_both_panes_above_760px(page: Page, mm_web_url: str, width: int) -> None:
    """The other side of the 760px edge: one pixel wider, both panes still show."""
    _boot(page, mm_web_url, width=width, height=900)
    _open(page, "sources", ".source-item")
    expect(page.locator(".chunk-card")).to_have_count(1)
    assert _pane(page, ".sources-sidebar")["shown"]
    assert _pane(page, ".chunks-browser")["shown"]


def _row_mark(page: Page, selector: str) -> dict[str, object]:
    return page.evaluate(
        """sel => {
          const el = document.querySelector(sel);
          const cs = getComputedStyle(el), bar = getComputedStyle(el, '::before');
          return {
            background: cs.backgroundColor,
            borders: [cs.borderTopWidth, cs.borderRightWidth, cs.borderBottomWidth,
                      cs.borderLeftWidth],
            bar: bar.content === 'none' ? null
              : {width: bar.width, background: bar.backgroundColor, position: bar.position,
                 edges: [bar.left, bar.top, bar.bottom], tall: parseFloat(bar.height) > 0},
          };
        }""",
        selector,
    )


def _open_row(page: Page, kind: str) -> tuple[str, str]:
    """Open one row of ``kind``; returns the selectors of the open row and of a closed one."""
    if kind == "source":
        _open(page, "sources", ".source-item")
        return ".source-item.active", ".source-item:not(.active)"
    _open(page, "timeline")
    if kind == "timeline-file":
        page.click("#tl-view-files")
        page.locator(".timeline-file-toggle").first.click()
        return ".timeline-file-item.tl-file-expanded", ".timeline-file-item:not(.tl-file-expanded)"
    page.locator(".timeline-item-toggle").first.click()
    return ".timeline-item.tl-item-expanded", ".timeline-item:not(.tl-item-expanded)"


@pytest.mark.parametrize("kind", ["source", "timeline-entry", "timeline-file"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_open_row_is_a_tint_with_a_leading_bar_and_no_card_border(
    page: Page, mm_web_url: str, theme: str, kind: str
) -> None:
    _boot(page, mm_web_url, theme=theme)
    opened, closed = _open_row(page, kind)
    _park_pointer(page)
    page.evaluate("document.activeElement.blur()")

    row = _row_mark(page, opened)
    assert row["background"] == _token(page, "--fill"), row
    assert row["bar"] == {
        "width": "2px",
        "background": _token(page, "--accent"),
        "position": "absolute",
        "edges": ["0px", "8px", "8px"],
        "tall": True,
    }, row
    assert row["borders"][1:] == ["0px", "0px", "0px"], row

    other = _row_mark(page, closed)
    assert other["bar"] is None, other
    assert other["background"] == TRANSPARENT, other
    assert other["borders"][1:] == ["0px", "0px", "0px"], other

    page.locator(closed).first.hover(position={"x": 5, "y": 5})
    assert _row_mark(page, closed)["background"] == _token(page, "--surface-hover")


@pytest.mark.parametrize("kind", ["source", "timeline-entry", "timeline-file"])
def test_open_row_bar_is_painted_in_forced_colors(page: Page, mm_web_url: str, kind: str) -> None:
    page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url)
    opened, _closed = _open_row(page, kind)
    assert _row_mark(page, opened)["bar"]["background"] == _token(page, "Highlight")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_chunk_delete_is_red_text_on_the_neutral_button(
    page: Page, mm_web_url: str, theme: str
) -> None:
    _boot(page, mm_web_url, theme=theme)
    _open(page, "sources", ".source-item")
    for name in ("delete", "edit"):
        expect(page.locator(f".chunk-card .card-{name}-btn")).to_be_visible()
    _park_pointer(page)
    seen = page.evaluate(
        """() => Object.fromEntries(['delete', 'edit'].map(name => {
          const cs = getComputedStyle(document.querySelector(`.chunk-card .card-${name}-btn`));
          return [name, [cs.color, cs.backgroundColor]];
        }))"""
    )
    assert seen["delete"] == [_token(page, "--danger"), seen["edit"][1]], seen
    assert seen["edit"][1] == _token(page, "--fill"), seen


def test_index_panel_is_a_plain_card(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "index")
    seen = page.evaluate(
        """() => { const cs = getComputedStyle(document.querySelector('.index-panels'));
                   return [cs.borderTopLeftRadius, cs.boxShadow]; }"""
    )
    assert seen == [_token(page, "--radius", "border-top-left-radius"), "none"]


@pytest.mark.parametrize(("tab", "field"), [("index", "add-title"), ("tags", "autotag-source")])
def test_field_labels_are_sentence_case_body_text(
    page: Page, mm_web_url: str, tab: str, field: str
) -> None:
    _boot(page, mm_web_url)
    _open(page, tab)
    seen = page.evaluate(
        """field => { const cs = getComputedStyle(document.querySelector(`label[for="${field}"]`));
                      return [cs.textTransform, cs.letterSpacing, cs.fontSize, cs.color]; }""",
        field,
    )
    assert seen == [
        "none",
        "normal",
        _token(page, "--text-base", "font-size"),
        _token(page, "--text"),
    ]


def _caption(page: Page, selector: str) -> dict[str, object]:
    return page.evaluate(
        """sel => { const cs = getComputedStyle(document.querySelector(sel));
                    return {background: cs.backgroundColor, border: cs.borderTopWidth,
                            borderBottom: cs.borderBottomWidth, size: cs.fontSize,
                            sans: cs.fontFamily === getComputedStyle(document.body).fontFamily,
                            color: cs.color}; }""",
        selector,
    )


@pytest.mark.parametrize(("tab", "selector"), [("tags", "#tags-stats"), ("timeline", "#tl-stats")])
def test_summary_line_is_a_caption_not_a_box(
    page: Page, mm_web_url: str, tab: str, selector: str
) -> None:
    _boot(page, mm_web_url)
    _open(page, tab)
    expect(page.locator(selector)).to_be_visible()
    assert _caption(page, selector) == {
        "background": TRANSPARENT,
        "border": "0px",
        "borderBottom": "0px",
        "size": _token(page, "--text-xs", "font-size"),
        "sans": True,
        "color": _token(page, "--muted"),
    }


def test_timeline_date_heading_is_sentence_case_text(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "timeline")
    seen = page.evaluate(
        """() => { const cs = getComputedStyle(document.querySelector('.timeline-date-heading'));
                   return [cs.textTransform, cs.color]; }"""
    )
    assert seen == ["none", _token(page, "--text")]


@pytest.mark.parametrize("width", [1280, 390])
def test_tags_cards_line_up_with_the_page_title(page: Page, mm_web_url: str, width: int) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "tags")
    card = page.locator(".tags-left").bounding_box()
    title = page.locator("#tab-tags .feature-page-header h2").bounding_box()
    assert card["x"] == title["x"], (card, title)
    assert card["x"] > page.locator("#tab-tags").bounding_box()["x"]


@pytest.mark.parametrize("width", [320, 390, 521, 760, 769, 901])
def test_long_tag_wraps_inside_its_pill_and_keeps_its_count(
    page: Page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "tags")
    seen = page.evaluate(
        """tag => {
          const wide = sel => { const el = document.querySelector(sel);
                                return el.scrollWidth - el.clientWidth; };
          const pill = [...document.querySelectorAll('.tag-cloud-item')]
            .find(el => el.dataset.tag === tag);
          const box = pill.getBoundingClientRect();
          const count = pill.querySelector('.tag-cloud-count').getBoundingClientRect();
          return {
            page: document.documentElement.scrollWidth - innerWidth,
            left: wide('.tags-left'), sort: wide('.tags-sort-seg'),
            label: pill.getAttribute('aria-label'),
            lines: (() => { const range = document.createRange();
                            range.selectNodeContents(pill.firstChild);
                            return new Set([...range.getClientRects()]
                              .map(line => Math.round(line.top))).size; })(),
            fits: pill.scrollWidth <= pill.clientWidth,
            pill: [box.left, box.right, box.top, box.bottom],
            count: [count.left, count.right, count.top, count.bottom, count.width],
            card: document.querySelector('.tags-left').getBoundingClientRect().right,
          };
        }""",
        LONG_TAG,
    )
    # The Auto-Tag card is left out: its hidden help tooltip is positioned past
    # the card's edge and counts towards ``scrollWidth`` without being seen.
    assert [seen[key] for key in ("page", "left", "sort")] == [0, 0, 0], seen
    assert seen["fits"], seen
    if width <= 390:
        assert seen["lines"] > 1, seen
    assert LONG_TAG in seen["label"], seen
    left, right, top, bottom = seen["pill"]
    assert right <= seen["card"], seen
    count = seen["count"]
    assert count[4] > 0 and left <= count[0] and count[1] <= right, seen
    assert top <= count[2] and count[3] <= bottom, seen


def test_cloud_tag_hover_and_focus_change_the_border_and_move_nothing(
    page: Page, mm_web_url: str
) -> None:
    _boot(page, mm_web_url)
    _open(page, "tags")
    _park_pointer(page)
    pill = page.locator(".tag-cloud-item").first

    def read() -> list[str]:
        return pill.evaluate(
            "el => { const cs = getComputedStyle(el); return [cs.transform, cs.borderTopColor]; }"
        )

    rest = read()
    assert rest[0] == "none", rest
    pill.hover()
    hovered = read()
    assert hovered[0] == "none" and hovered[1] != rest[1], (rest, hovered)
    _park_pointer(page)
    assert read() == rest
    page.keyboard.press("Tab")
    pill.focus()
    focused = read()
    assert focused[0] == "none" and focused[1] != rest[1], (rest, focused)


def _day(page: Page, index: int) -> dict[str, object]:
    return page.evaluate(
        """index => {
          const col = document.querySelectorAll('.tl-heatmap-col')[index];
          const bar = getComputedStyle(col.querySelector('.tl-heatmap-bar'));
          const label = getComputedStyle(col.querySelector('.tl-heatmap-label'));
          const count = getComputedStyle(col.querySelector('.tl-heatmap-count'));
          return {active: col.classList.contains('active'), width: bar.width,
                  opacity: bar.opacity, fill: bar.backgroundColor, shadow: bar.boxShadow,
                  transform: bar.transform, weight: label.fontWeight, label: label.color,
                  size: label.fontSize, count: count.opacity};
        }""",
        index,
    )


def test_selected_day_differs_from_a_hovered_one(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "timeline")
    expect(page.locator(".tl-heatmap-col")).to_have_count(2)
    _park_pointer(page)
    resting = {
        "active": False,
        "width": "18px",
        "opacity": "0.5",
        "fill": _token(page, "--accent"),
        "shadow": "none",
        "transform": "none",
        "weight": "400",
        "label": _token(page, "--muted"),
        "size": _token(page, "--text-xs", "font-size"),
        "count": "0",
    }
    assert _day(page, 0) == resting

    page.locator(".tl-heatmap-col").first.click()
    _park_pointer(page)
    assert _day(page, 0) == {
        **resting,
        "active": True,
        "width": "22px",
        "opacity": "1",
        "weight": "700",
        "label": _token(page, "--text"),
        "count": "1",
    }
    page.locator(".tl-heatmap-col").nth(1).hover()
    assert _day(page, 1) == {**resting, "opacity": "1", "count": "1"}

    page.click(".tl-date-filter-clear")
    _park_pointer(page)
    assert _day(page, 0) == resting


def test_sources_sort_track_scrolls_in_the_narrowest_sidebar(page: Page, mm_web_url: str) -> None:
    """The divider lets the sidebar go down to 200px, less than four labels need."""
    _boot(page, mm_web_url)
    _open(page, "sources")
    page.evaluate(
        "document.querySelector('.sources-layout').style.setProperty('--sources-width', '200px')"
    )
    seen = page.evaluate(
        """() => {
          const row = document.querySelector('.sources-sort-row');
          const side = document.querySelector('.sources-sidebar');
          const last = row.querySelector('.sources-sort-btn:last-child');
          last.focus();
          const box = last.getBoundingClientRect(), track = row.getBoundingClientRect();
          return {sidebar: side.getBoundingClientRect().width, overflowX: getComputedStyle(row).overflowX,
                  needsScroll: row.scrollWidth > row.clientWidth, scrolled: row.scrollLeft > 0,
                  sidebarMoved: side.scrollLeft, lastInside: box.right <= track.right + 0.5,
                  under: document.elementFromPoint(box.right - 4, box.top + box.height / 2) === last};
        }"""
    )
    assert seen == {
        "sidebar": 200,
        "overflowX": "auto",
        "needsScroll": True,
        "scrolled": True,
        "sidebarMoved": 0,
        "lastInside": True,
        "under": True,
    }


@pytest.mark.parametrize("width", [320, 390, 760, 769, 901, 1280])
def test_tag_list_actions_float_over_the_row_and_stay_in_the_card(
    page: Page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "tags")
    page.click("#tags-list-btn")
    row = page.locator(".tag-row").first
    expect(row).to_be_visible()
    _park_pointer(page)

    def read() -> dict[str, object]:
        return row.evaluate(
            """row => {
              const card = document.querySelector('.tags-left'), actions = row.querySelector('.tag-actions');
              const a = actions.getBoundingClientRect(), r = row.getBoundingClientRect();
              const c = card.getBoundingClientRect();
              return {opacity: getComputedStyle(actions).opacity, buttons: actions.children.length,
                      inRow: a.left >= r.left && a.right <= r.right && a.top >= r.top - 0.5
                             && a.bottom <= r.bottom + 0.5,
                      inCard: a.right <= c.right, rowInCard: r.right <= c.right,
                      card: card.scrollWidth - card.clientWidth,
                      page: document.documentElement.scrollWidth - innerWidth};
            }"""
        )

    fits = {"buttons": 3, "inRow": True, "inCard": True, "rowInCard": True, "card": 0, "page": 0}
    assert read() == {**fits, "opacity": "0"}
    row.hover(position={"x": 5, "y": 5})
    assert read() == {**fits, "opacity": "1"}
    _park_pointer(page)
    page.keyboard.press("Tab")
    row.locator(".tag-action-btn").first.focus()
    assert read() == {**fits, "opacity": "1"}
