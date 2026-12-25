"""Sources, Index, Tags and Timeline: the shared look, measured in a browser.

The four data tabs share one segmented control and one kind of row. These
specs read computed styles and boxes, because what they pin is not visible in
the markup: which state paints which token, that selecting moves no box, and
which element scrolls.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs
from .test_l5_btn_danger_contrast import _contrast_ratio, _disable_transitions

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
TRANSPARENT = "rgba(0, 0, 0, 0)"
# No hyphen or space: only ``overflow-wrap: anywhere`` can break it.
LONG_TAG = "a_tag_name_that_is_far_too_long_to_fit_on_one_line_of_a_narrow_phone_screen_9000"
SYSTEM_TAG = "from-claude-code"
LONG_FILE = "a-very-long-file-name-that-does-not-fit-on-a-narrow-phone-screen-at-all.md"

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


TALL = "\n".join(
    f"Line {number} of a chunk that is taller than the fold." for number in range(1, 31)
)


def _boot(
    page: Page,
    url: str,
    *,
    width: int = 1280,
    height: int = 800,
    theme: str = "light",
    files: int = 2,
    tall: bool = False,
    tier: str | None = None,
    more_tags: int = 0,
    timeline: list[dict[str, object]] | None = None,
):
    """Open the app with ``files`` files in one folder, three tags and a timeline.

    Each file has one short chunk. With ``tall``, ``first.md`` has that chunk
    and six that are taller than the 120px fold. ``tier`` is the folder's
    tier (a ``"user"`` folder also gets a Remove action), ``more_tags`` adds
    that many short tags, and ``timeline`` replaces the two timeline entries.
    """
    page.set_viewport_size({"width": width, "height": height})
    page.add_init_script(f"try {{ localStorage.setItem('m2m-theme', '{theme}'); }} catch (e) {{}}")
    install_default_stubs(page)
    directory = {
        "path": MEMORY_DIR,
        "provider": "user",
        "category": "user",
        "exists": True,
        "chunk_count": files,
        "file_count": files,
        "source_file_count": files,
    }
    if tier:
        directory["tier"] = tier
    names = ["first.md", "second.md"] + [f"note-{number:02d}.md" for number in range(3, files + 1)]
    sources = [
        {
            "path": f"{MEMORY_DIR}/{name}",
            "memory_dir": MEMORY_DIR,
            "chunk_count": 1,
            "namespaces": ["work"],
            "last_indexed_at": "2026-12-22T03:00:00Z",
        }
        for name in names
    ]
    tags = [
        {"tag": "alpha", "count": 5},
        {"tag": LONG_TAG, "count": 2},
        {"tag": SYSTEM_TAG, "count": 1},
    ] + [{"tag": f"topic-{number:02d}", "count": 1} for number in range(1, more_tags + 1)]

    def listing(route, request) -> None:
        rows = [
            chunk for chunk in CHUNKS if str(chunk["source_file"]).rsplit("/", 1)[1] in request.url
        ]
        if tall and "first.md" in request.url:
            rows += [
                _chunk(10 + n, name="first.md", created="2026-12-20T03:00:00Z", content=TALL)
                for n in range(6)
            ]
        route.fulfill(json={"chunks": rows, "total": len(rows)})

    page.route("**/api/memory-dirs/status", lambda route: route.fulfill(json={"dirs": [directory]}))
    page.route(
        "**/api/sources?limit=10000",
        lambda route: route.fulfill(json={"sources": sources, "total": len(sources)}),
    )
    # Home draws its recent sources from the statistics.
    page.route(
        "**/api/stats",
        lambda route: route.fulfill(json={"home_sources": sources, "home_recent_sources": sources}),
    )
    page.route("**/api/chunks?source=**", listing)
    page.route("**/api/tags", lambda route: route.fulfill(json={"tags": tags, "total": len(tags)}))
    page.route(
        "**/api/timeline?**",
        lambda route: route.fulfill(json={"chunks": timeline or CHUNKS, "has_more": False}),
    )
    goto_after_i18n_init(page, url, lang="en")
    # Both themes of a parametrized test would measure one if the stored
    # choice stopped being read.
    assert page.locator("html").get_attribute("data-theme") == theme
    _disable_transitions(page)


def _open(page: Page, tab: str, first_click: str | None = None) -> None:
    page.click(f'.tab-btn[data-tab="{tab}"]')
    if tab == "sources":
        expect(page.locator(".source-item").first).to_be_visible()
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


@pytest.fixture
def touch_page(browser: Browser) -> Iterator[Page]:
    """A page on a touch screen: no hover, and taps instead of clicks.

    Seeded like the ``page`` of every browser spec here (``_returning_install``),
    or Simple mode would hide the Tags and Timeline tabs.
    """
    context = browser.new_context(has_touch=True, is_mobile=True)
    page = context.new_page()
    page.add_init_script(
        "try {"
        " localStorage.setItem('m2m-app-initialized', '1');"
        " localStorage.setItem('m2m-app-simple', '0');"
        " } catch (e) {}"
    )
    try:
        yield page
    finally:
        context.close()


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


def _contrast(page: Page, selector: str, index: int = 0) -> float:
    """Text contrast of an element against what is painted behind it.

    Backgrounds here are translucent tints, so every ancestor's fill is drawn
    in turn on one canvas pixel, and the text colour on top of the result.
    """
    fg, bg = (
        page.locator(selector)
        .nth(index)
        .evaluate(
            """el => {
          const canvas = document.createElement('canvas');
          canvas.width = canvas.height = 1;
          const pen = canvas.getContext('2d', {willReadFrequently: true});
          const pixel = () => [...pen.getImageData(0, 0, 1, 1).data].slice(0, 3);
          const chain = [];
          for (let node = el; node; node = node.parentElement) chain.unshift(node);
          pen.fillStyle = '#fff';
          pen.fillRect(0, 0, 1, 1);
          for (const node of chain) {
            pen.fillStyle = getComputedStyle(node).backgroundColor;
            pen.fillRect(0, 0, 1, 1);
          }
          const bg = pixel();
          pen.fillStyle = getComputedStyle(el).color;
          pen.fillRect(0, 0, 1, 1);
          return [pixel(), bg];
        }"""
        )
    )
    assert fg != bg, (selector, fg, bg)
    return _contrast_ratio(tuple(fg), tuple(bg))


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
    # The pointer is still on the item it selected: selected and hovered.
    assert painted(_items(page, track, item, selected)[target]) == on
    _park_pointer(page)
    after = _items(page, track, item, selected)
    assert [i for i, row in enumerate(after) if row["selected"]] == [target], after
    for index, row in enumerate(after):
        assert painted(row) == (on if row["selected"] else off), row
        assert _contrast(page, f"{track} {item}", index) >= 4.5, (index, row)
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


@pytest.mark.parametrize("width", [320, 520])
def test_timeline_view_items_fill_their_full_width_track(
    page: Page, mm_web_url: str, width: int
) -> None:
    """At 520px and below the track spans the tab, and no part of it is left empty."""
    _boot(page, mm_web_url, width=width)
    _open(page, "timeline")
    seen = page.evaluate(
        """() => {
          const box = el => el.getBoundingClientRect();
          const track = box(document.querySelector('.tl-view-toggle'));
          const items = [...document.querySelectorAll('.tl-view-btn')].map(box);
          return {spans: track.width >= innerWidth - 48,
                  before: items[0].left - track.left,
                  between: items[1].left - items[0].right,
                  after: track.right - items[1].right};
        }"""
    )
    assert seen["spans"], seen
    assert all(0 <= seen[gap] <= 6 for gap in ("before", "between", "after")), seen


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
    count = len(_items(page, track, item, selected))
    # The first and the last item: a ring outside the item would be cut there.
    for end in (count - 1, 0):
        page.locator(f"{track} {item}").nth(end).click()
        _park_pointer(page)
        page.keyboard.press("Tab")  # keyboard modality, so :focus-visible applies
        page.locator(f"{track} {item}").nth(end).focus()
        row = _items(page, track, item, selected)[end]
        assert row["selected"], (end, row)
        assert row["outline"] == ["solid", "2px", "-2px"], (end, row)
        assert row["shadow"] == "none", (end, row)
        assert row["background"] == _token(page, "--surface-raised"), (end, row)
        assert row["border"] == ["1px", "solid", _token(page, "--border-strong")], (end, row)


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

    chosen = page.locator(".source-item").first
    chosen.click()
    expect(page.locator(".chunks-browser")).to_be_visible()
    detail = _pane(page, ".chunks-browser")
    assert not _pane(page, ".sources-sidebar")["shown"]
    assert detail["bottom"] == pytest.approx(panel["bottom"], abs=1), (detail, panel)
    back = page.locator(".sources-mobile-back")
    expect(back).to_be_in_viewport()
    back.click()
    expect(page.locator(".sources-sidebar")).to_be_visible()
    expect(chosen).to_be_focused()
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
            background: cs.backgroundColor, shadow: cs.boxShadow,
            borders: [cs.borderTopWidth, cs.borderRightWidth, cs.borderBottomWidth,
                      cs.borderLeftWidth],
            bar: bar.content === 'none' ? null
              : {width: bar.width, background: bar.backgroundColor, position: bar.position,
                 edges: [bar.left, bar.top, bar.bottom],
                 // The row's padding box, less the 8px inset at each end.
                 tall: Math.abs(parseFloat(bar.height) - (el.clientHeight - 16)) <= 1},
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
    assert row["shadow"] == "none", row
    assert row["bar"] == {
        "width": "2px",
        "background": _token(page, "--accent"),
        "position": "absolute",
        "edges": ["0px", "8px", "8px"],
        "tall": True,
    }, row
    assert row["borders"][1:] == ["0px", "0px", "0px"], row
    # Hovering the open row changes none of it: the tint is not the hover fill.
    page.locator(opened).first.hover(position={"x": 5, "y": 5})
    assert _row_mark(page, opened) == row
    _park_pointer(page)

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
    assert _contrast(page, ".chunk-card .card-delete-btn") >= 4.5

    delete = page.locator(".chunk-card .card-delete-btn").first
    delete.hover()
    hovered = delete.evaluate(
        "el => { const cs = getComputedStyle(el); return [cs.color, cs.backgroundColor]; }"
    )
    assert hovered == [_token(page, "--danger"), _token(page, "--fill-strong")], hovered
    assert _contrast(page, ".chunk-card .card-delete-btn") >= 4.5


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_hovered_delete_actions_stay_readable_on_a_tinted_row(
    page: Page, mm_web_url: str, theme: str
) -> None:
    """The row under the button is tinted too: open, or hovered with it."""
    _boot(page, mm_web_url, theme=theme)
    _open(page, "sources")
    row = page.locator(".source-item").first
    delete = row.locator(".source-del-btn")
    delete.hover()
    contrast = {"hovered row": _contrast(page, ".source-item .source-del-btn")}
    row.click(position={"x": 5, "y": 5})
    expect(row).to_have_class("source-item active")
    delete.hover()
    contrast["open row"] = _contrast(page, ".source-item .source-del-btn")

    _open(page, "tags")
    page.click("#tags-list-btn")
    page.locator(".tag-row").first.hover(position={"x": 5, "y": 5})
    page.locator(".tag-row .tag-action-danger").first.hover()
    contrast["tag row"] = _contrast(page, ".tag-row .tag-action-danger")
    assert {name: ratio for name, ratio in contrast.items() if ratio < 4.5} == {}, contrast


def test_index_panel_is_a_plain_card(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "index")
    seen = page.evaluate(
        """() => { const cs = getComputedStyle(document.querySelector('.index-panels'));
                   return [cs.borderTopLeftRadius, cs.boxShadow]; }"""
    )
    assert seen == [_token(page, "--radius", "border-top-left-radius"), "none"]


@pytest.mark.parametrize("height", [800, 600])
def test_index_card_holds_its_form_in_a_short_window(
    page: Page, mm_web_url: str, height: int
) -> None:
    """The card is as tall as its form, and the tab scrolls to the end of it."""
    _boot(page, mm_web_url, height=height)
    _open(page, "index")
    seen = page.evaluate(
        """() => {
          const layout = document.querySelector('.index-layout');
          const card = document.querySelector('.index-panels');
          const add = document.querySelector('#add-btn');
          layout.scrollTop = layout.scrollHeight;
          const bottom = el => el.getBoundingClientRect().bottom;
          return {spills: card.scrollHeight - card.clientHeight,
                  inCard: bottom(add) <= bottom(card),
                  reached: bottom(card) <= bottom(layout)};
        }"""
    )
    assert seen == {"spills": 0, "inCard": True, "reached": True}


@pytest.mark.parametrize(
    ("tab", "field"),
    [("index", "add-title"), ("tags", "autotag-source"), ("settings", "exp-source")],
)
def test_field_labels_are_sentence_case_body_text(
    page: Page, mm_web_url: str, tab: str, field: str
) -> None:
    """One class serves the Index and Tags forms and Settings > Export."""
    _boot(page, mm_web_url)
    _open(page, tab)
    if tab == "settings":
        page.click('.settings-nav-group[data-group="data"]')  # collapsed at first
        page.click('.settings-nav-btn[data-section="export"]')
    expect(page.locator(f'label[for="{field}"]')).to_be_visible()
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
    page.locator(".sources-sort-btn").first.focus()
    for _ in range(3):
        page.keyboard.press("Tab")
    expect(page.locator(".sources-sort-btn").last).to_be_focused()
    seen = page.evaluate(
        """() => {
          const row = document.querySelector('.sources-sort-row');
          const side = document.querySelector('.sources-sidebar');
          const last = row.querySelector('.sources-sort-btn:last-child');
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
@pytest.mark.parametrize("tag", ["alpha", LONG_TAG], ids=["short", "long"])
def test_tag_list_actions_float_over_the_row_and_stay_in_the_card(
    page: Page, mm_web_url: str, width: int, tag: str
) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "tags")
    page.click("#tags-list-btn")
    row = page.locator(".tag-row").filter(has=page.locator(f'.tag-name[title="{tag}"]'))
    expect(row).to_have_count(1)
    _park_pointer(page)

    def read() -> dict[str, object]:
        return row.evaluate(
            """row => {
              const card = document.querySelector('.tags-left');
              const actions = row.querySelector('.tag-actions');
              const a = actions.getBoundingClientRect(), r = row.getBoundingClientRect();
              const c = card.getBoundingClientRect();
              const centre = box => document.elementFromPoint(
                box.left + box.width / 2, box.top + box.height / 2);
              const count = row.querySelector('.tag-count');
              return {
                opacity: getComputedStyle(actions).opacity,
                // Each button is what a click on its centre would reach.
                reachable: [...actions.children].map(
                  button => centre(button.getBoundingClientRect()) === button),
                // The count is under the actions; a click there reaches the row.
                countHit: row.contains(centre(count.getBoundingClientRect()))
                  && !actions.contains(centre(count.getBoundingClientRect())),
                inRow: a.left >= r.left && a.right <= r.right && a.top >= r.top - 0.5
                       && a.bottom <= r.bottom + 0.5,
                inCard: a.right <= c.right, rowInCard: r.right <= c.right,
                nameAndCount: row.querySelector('.tag-name').getBoundingClientRect().width > 0
                  && count.getBoundingClientRect().right <= r.right,
                card: card.scrollWidth - card.clientWidth,
                page: document.documentElement.scrollWidth - innerWidth,
              };
            }"""
        )

    fits = {
        "inRow": True,
        "inCard": True,
        "rowInCard": True,
        "nameAndCount": True,
        "card": 0,
        "page": 0,
    }
    hidden = {**fits, "opacity": "0", "reachable": [False] * 3, "countHit": True}
    shown = {**fits, "opacity": "1", "reachable": [True] * 3, "countHit": False}
    assert read() == hidden
    row.hover(position={"x": 5, "y": 5})
    assert read() == shown
    _park_pointer(page)
    assert read() == hidden
    page.keyboard.press("Tab")
    row.locator(".tag-action-btn").first.focus()
    assert read() == shown


def test_a_tap_on_a_tag_rows_count_searches_for_the_tag(touch_page: Page, mm_web_url: str) -> None:
    """The hidden actions lie over the count; they must not take its tap."""
    page = touch_page
    _boot(page, mm_web_url, width=390)
    assert page.evaluate("matchMedia('(hover: none)').matches")
    _open(page, "tags")
    page.click("#tags-list-btn")
    row = page.locator(".tag-row").first
    expect(row).to_be_visible()
    box = row.locator(".tag-count").bounding_box()
    page.touchscreen.tap(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    expect(page.locator(".tab-btn.active")).to_have_attribute("data-tab", "search")
    expect(page.locator("#tag-manage-modal, .tag-manage-dialog").first).to_be_hidden()


@pytest.mark.parametrize("width", [640, 1280])
def test_sources_list_is_the_box_that_scrolls_and_loads_more(
    page: Page, mm_web_url: str, width: int
) -> None:
    """Scrolling the list, with no click, shows the next ten files of a folder."""
    _boot(page, mm_web_url, width=width, height=700, files=30)
    _open(page, "sources")
    expect(page.locator(".source-item")).to_have_count(10)
    expect(page.locator(".source-category-more-row[data-auto-more]")).to_have_count(1)

    page.locator("#sources-list").evaluate("el => el.scrollTo(0, el.scrollHeight)")
    expect(page.locator(".source-item")).to_have_count(20)
    seen = page.evaluate(
        """() => {
          const list = document.querySelector('#sources-list');
          const head = document.querySelector('.source-vendor-product-header');
          const side = document.querySelector('.sources-sidebar');
          return {
            list: list.scrollTop > 0,
            others: ['#tab-sources', '.sources-view', '.sources-layout', '.sources-sidebar']
              .map(sel => document.querySelector(sel).scrollTop),
            // The folder's header stays at the top of the list, on the sidebar's surface.
            pinned: Math.abs(head.getBoundingClientRect().top - list.getBoundingClientRect().top) <= 1,
            head: getComputedStyle(head).backgroundColor,
            side: getComputedStyle(side).backgroundColor,
          };
        }"""
    )
    assert seen["list"] and seen["others"] == [0, 0, 0, 0] and seen["pinned"], seen
    assert seen["head"] == seen["side"] == _token(page, "--surface"), seen


def test_sources_detail_scrolls_under_its_back_button(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, width=640, height=700, tall=True)
    _open(page, "sources", ".source-item")
    expect(page.locator(".chunk-card")).to_have_count(7)
    detail = page.locator(".chunks-browser")
    detail.evaluate("el => el.scrollTo(0, el.scrollHeight)")
    assert detail.evaluate("el => el.scrollTop") > 0
    assert page.evaluate("document.querySelector('#tab-sources').scrollTop") == 0
    expect(page.locator(".sources-mobile-back")).to_be_in_viewport()


def test_only_a_chunk_taller_than_the_fold_can_be_opened(page: Page, mm_web_url: str) -> None:
    """The fold is 120px in the stylesheet and in the script that marks the cards."""
    _boot(page, mm_web_url, tall=True)
    _open(page, "sources", ".source-item")
    cards = page.locator(".chunk-card")
    expect(cards).to_have_count(7)
    expect(page.locator(".chunk-card-collapsible")).to_have_count(6)
    expect(cards.first).not_to_have_class("chunk-card chunk-card-collapsible")

    folded = page.locator(".chunk-card-collapsible").first
    content = folded.locator(".chunk-card-content")
    assert content.evaluate("el => [el.clientHeight, el.scrollHeight > 120]") == [120, True]
    content.click()
    expect(content).to_have_class("chunk-card-content expanded")
    assert content.evaluate("el => el.clientHeight >= el.scrollHeight - 1 && el.clientHeight > 120")
    content.click()
    expect(content).to_have_class("chunk-card-content")
    assert content.evaluate("el => el.clientHeight") == 120


def test_home_namespace_badge_uses_the_caption_size(page: Page, mm_web_url: str) -> None:
    """The badge class comes from Sources and is also drawn on Home."""
    _boot(page, mm_web_url)
    page.click('.tab-btn[data-tab="home"]')
    badge = page.locator(".home-recent-item .source-ns-badge").first
    expect(badge).to_be_visible()
    assert badge.evaluate("el => getComputedStyle(el).fontSize") == _token(
        page, "--text-xs", "font-size"
    )


@pytest.mark.parametrize(("width", "cut"), [(320, True), (520, True), (1280, False)])
def test_long_timeline_file_name_is_cut_short_inside_its_row(
    page: Page, mm_web_url: str, width: int, cut: bool
) -> None:
    """A file name wider than the row ends in an ellipsis; it widens nothing."""
    entries = [
        _chunk(1, name=LONG_FILE, created="2026-12-20T03:00:00Z"),
        _chunk(2, name="second.md", created="2026-12-22T03:00:00Z"),
    ]
    _boot(page, mm_web_url, width=width, timeline=entries)
    _open(page, "timeline")
    page.click("#tl-view-files")
    row = page.locator(".timeline-file-item").filter(
        has=page.locator(f'.timeline-file-name[title$="{LONG_FILE}"]')
    )
    expect(row).to_have_count(1)
    # On a phone the stacked controls push the list below the first screen.
    row.scroll_into_view_if_needed()
    _park_pointer(page)
    seen = row.evaluate(
        """row => {
          const part = sel => row.querySelector(sel);
          const box = sel => part(sel).getBoundingClientRect();
          const name = part('.timeline-file-name'), list = document.querySelector('.timeline-list');
          const r = row.getBoundingClientRect(), open = box('.tl-file-open-source');
          const centre = b => document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
          return {
            list: list.scrollWidth - list.clientWidth,
            page: document.documentElement.scrollWidth - innerWidth,
            cut: name.scrollWidth > name.clientWidth,
            ellipsis: getComputedStyle(name).textOverflow,
            name: box('.timeline-file-name').width,
            // Left to right, nothing over anything else, all of it in the row.
            order: box('.timeline-file-name').right <= box('.tl-file-count').left
              && box('.tl-file-count').right <= box('.tl-file-time').left
              && box('.tl-file-time').right <= open.left && open.right <= r.right,
            shown: ['.tl-file-count', '.tl-file-time'].map(sel => box(sel).width > 0),
            nameHit: centre(box('.timeline-file-name')) === name,
            openHit: centre(open) === part('.tl-file-open-source'),
          };
        }"""
    )
    # Narrowest at 320px, where the 44px-tall Open button and the time leave
    # the name 38px: cut short, not squeezed out.
    assert seen.pop("name") >= 30, seen
    assert seen == {
        "list": 0,
        "page": 0,
        "cut": cut,
        "ellipsis": "ellipsis",
        "order": True,
        "shown": [True, True],
        "nameHit": True,
        "openHit": True,
    }

    row.locator(".timeline-file-name").click()
    expect(row).to_have_class("timeline-file-item tl-file-expanded")
    row.locator(".tl-file-open-source").click()
    expect(page.locator(".tab-btn.active")).to_have_attribute("data-tab", "sources")


@pytest.mark.parametrize("width", [901, 1280])
def test_a_long_tag_list_scrolls_inside_the_tags_tab(
    page: Page, mm_web_url: str, width: int
) -> None:
    """Wider than 768px the tab is the box that scrolls; nothing else was."""
    _boot(page, mm_web_url, width=width, height=700, more_tags=40)
    _open(page, "tags")
    page.click("#tags-list-btn")
    rows = page.locator(".tag-row")
    expect(rows).to_have_count(42)
    last = rows.last
    expect(last).not_to_be_in_viewport()

    # The wheel, as a user turns it: a script can scroll a box that hides its
    # overflow, a wheel cannot.
    rows.first.hover(position={"x": 5, "y": 5})
    page.mouse.wheel(0, 20000)
    expect(last).to_be_in_viewport(ratio=1)
    seen = last.evaluate(
        """row => {
          const tab = document.querySelector('#tab-tags'), box = row.getBoundingClientRect();
          return {tab: tab.scrollTop > 0, overflowX: getComputedStyle(tab).overflowX,
                  page: [scrollY, document.documentElement.scrollTop, document.body.scrollTop],
                  hit: row.contains(document.elementFromPoint(box.left + 20, box.top + box.height / 2))};
        }"""
    )
    assert seen == {"tab": True, "overflowX": "hidden", "page": [0, 0, 0], "hit": True}
    # The Auto-Tag card follows the scroll, so it stays beside any row.
    expect(page.locator(".tags-right")).to_be_in_viewport(ratio=1)


def _source_actions(page: Page) -> dict[str, dict[str, object]]:
    """The folder's actions and the first file's: shown or not, and where."""
    return page.evaluate(
        """() => {
          const centre = b => document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
          const read = (sel, host) => {
            const el = document.querySelector(sel), box = el.getBoundingClientRect();
            const row = el.closest(host).getBoundingClientRect();
            return {
              opacity: getComputedStyle(el).opacity,
              floats: getComputedStyle(el).position === 'absolute',
              labels: [...el.children].map(button => button.textContent.trim()),
              // Each button is what a click on its centre would reach.
              reachable: [...el.children].every(
                button => centre(button.getBoundingClientRect()) === button),
              inRow: box.left >= row.left - 0.5 && box.right <= row.right + 0.5
                && box.top >= row.top - 0.5 && box.bottom <= row.bottom + 0.5,
            };
          };
          return {folder: read('.source-group-actions', '.source-group-header'),
                  file: read('.source-item-actions', '.source-item')};
        }"""
    )


FOLDER_ACTIONS = {"labels": ["Open", "Reindex", "Delete"], "reachable": True, "inRow": True}
FILE_ACTIONS = {"labels": ["Reindex", "Delete"], "reachable": True, "inRow": True}


def test_source_actions_show_on_hover_and_on_keyboard_focus(page: Page, mm_web_url: str) -> None:
    """With a pointer the actions are hidden until the row is hovered or focused."""
    _boot(page, mm_web_url, tier="user")
    assert page.evaluate("matchMedia('(hover: hover)').matches")
    _open(page, "sources")
    _park_pointer(page)
    # The hidden folder actions lie over the path, so they take no clicks.
    hidden = {
        "folder": {**FOLDER_ACTIONS, "opacity": "0", "floats": True, "reachable": False},
        "file": {**FILE_ACTIONS, "opacity": "0", "floats": False},
    }
    folder_shown = {**hidden, "folder": {**hidden["folder"], "opacity": "1", "reachable": True}}
    file_shown = {**hidden, "file": {**hidden["file"], "opacity": "1"}}
    assert _source_actions(page) == hidden

    page.locator(".source-group-header").first.hover(position={"x": 5, "y": 5})
    assert _source_actions(page) == folder_shown
    _park_pointer(page)
    assert _source_actions(page) == hidden
    page.locator(".source-item").first.hover(position={"x": 5, "y": 5})
    assert _source_actions(page) == file_shown
    _park_pointer(page)
    assert _source_actions(page) == hidden

    page.keyboard.press("Tab")
    page.locator(".source-group-actions button").first.focus()
    assert _source_actions(page) == folder_shown
    page.locator(".source-action-btn").first.focus()
    assert _source_actions(page) == file_shown


def test_source_actions_are_always_shown_on_a_wide_touch_screen(
    touch_page: Page, mm_web_url: str
) -> None:
    """No hover to show them: the folder's go on a line of their own."""
    page = touch_page
    _boot(page, mm_web_url, tier="user")
    assert page.evaluate("matchMedia('(hover: none)').matches && innerWidth") == 1280
    _open(page, "sources")
    assert _source_actions(page) == {
        "folder": {**FOLDER_ACTIONS, "opacity": "1", "floats": False},
        "file": {**FILE_ACTIONS, "opacity": "1", "floats": False},
    }


def test_folder_actions_are_always_shown_in_a_narrow_window(page: Page, mm_web_url: str) -> None:
    """At 760px and below the folder's actions do not wait for a hover."""
    _boot(page, mm_web_url, width=760, tier="user")
    assert page.evaluate("matchMedia('(hover: hover)').matches")
    _open(page, "sources")
    _park_pointer(page)
    assert _source_actions(page)["folder"] == {**FOLDER_ACTIONS, "opacity": "1", "floats": False}
