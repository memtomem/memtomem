"""The Connections sections (Overview, lists, Projects, Hooks, Wiki), measured in a browser.

The shell they share with Settings is covered by ``test_web_settings_sections``.
These specs fill each section and read computed styles and boxes: one box per
list with rows inside, one mark for the selected row, the shared segmented
control, and text and controls that stay readable and inside the pane.
"""

from __future__ import annotations

import copy
import re

import pytest
from playwright.sync_api import Page, expect

from .test_l5_btn_danger_contrast import _contrast_ratio
from .test_settings_hooks_detail import _MIXED_GET
from .test_web_settings_sections import CONNECTIONS, STUCK, TRANSPARENT, _boot, _open, _token
from .test_wiki_gateway import _stub_wiki

pytestmark = pytest.mark.browser

PANE = "#tab-context-gateway .settings-content"


def _scope(scope_id: str, label: str, **extra: object) -> dict[str, object]:
    return {
        "scope_id": scope_id,
        "project_scope_id": scope_id,
        "label": label,
        "root": f"/work/{scope_id or 'planner'}",
        "tier": "project",
        "sources": ["known-projects"] if scope_id else ["server-cwd"],
        "missing": False,
        "stale": False,
        "experimental": False,
        "enabled": True,
        "sync_eligible": True,
        "counts": {"skills": 2, "commands": 1, "agents": 3, "mcp-servers": 4},
        **extra,
    }


SCOPES = {
    "target_scope": "project_shared",
    "scopes": [
        _scope("", "Planner"),
        _scope("alpha", "Alpha"),
        _scope("ghost", "Ghost", missing=True),
    ],
}
RUNTIMES = {
    "project_root": "/work/planner",
    "runtimes": [
        {"name": "claude", "installed": True, "registered": True},
        {"name": "codex", "installed": True, "registered": False},
    ],
}
SKILLS = {
    "skills": [
        {
            "name": name,
            "canonical_path": f".memtomem/skills/{name}",
            "target_scope": "project_shared",
            "runtimes": [
                {"runtime": "claude_skills", "status": "in sync"},
                {"runtime": "codex_skills", "status": "out of sync"},
                {"runtime": "kimi_skills", "status": "missing target"},
            ],
        }
        for name in ("release-notes", "triage-bug")
    ]
}
KIND = {
    "total": 2,
    "in_sync": 1,
    "out_of_sync": 1,
    "missing_target": 0,
    "missing_canonical": 0,
    "error": 0,
    "parse_error": 0,
}
OVERVIEW = {
    **{kind: KIND for kind in ("skills", "commands", "agents", "mcp_servers")},
    "settings": {**KIND, "status": "out_of_sync"},
    "project_root": "/work/planner",
    "detected_runtimes": [{"name": "claude", "available": True}],
}
GLOBAL = {
    "store": {"skills": 2, "commands": 1, "agents": 1},
    "pull_drift": {
        "has_pull_drift": True,
        "rows": [
            {
                "kind": "skills",
                "name": "release-notes",
                "verdict": "differs",
                "runtimes": ["claude"],
            },
            {"kind": "commands", "name": "standup", "verdict": "error", "reason": "Unreadable."},
            {"kind": "agents", "name": "reviewer", "verdict": "identical", "runtimes": []},
        ],
    },
}


# A rule waiting to be added, one in step, and the two the target file holds.
HOOKS = {
    **_MIXED_GET,
    "target_hooks": {
        "configured": [_MIXED_GET["hooks"][state][0] for state in ("synced", "pending")],  # type: ignore[index]
        "target_only": [],
    },
}


def _start(page: Page, url: str, **options: object) -> None:
    _boot(page, url, **options)  # type: ignore[arg-type]
    for pattern, payload in {
        "**/api/context/projects**": SCOPES,
        "**/api/context/runtimes**": RUNTIMES,
        "**/api/context/skills**": SKILLS,
        "**/api/context/overview**": OVERVIEW,
        "**/api/context/status-global**": GLOBAL,
        "**/api/settings-sync**": HOOKS,
    }.items():
        page.route(pattern, lambda route, _request, body=payload: route.fulfill(json=body))
    _stub_wiki(page)


def _show(page: Page, section: str) -> None:
    """Open a section and wait for its own content."""
    _open(page, "context-gateway", section)
    filled = {
        "ctx-overview": ".ctx-overview-stat",
        "ctx-global": ".ctx-global-row",
        "ctx-projects": ".ctx-portal-row",
        "ctx-skills": ".ctx-card",
        "hooks-sync": ".hooks-rule-row",
        "ctx-wiki": ".wiki-item",
        # Nothing is stored here, so the settled list is its empty state.
        **dict.fromkeys(("ctx-commands", "ctx-agents", "ctx-mcp-servers"), ".empty-state-hint"),
    }.get(section)
    if filled:
        expect(page.locator(f"#settings-{section} {filled}").first).to_be_visible()
    if section in {"ctx-skills", "ctx-commands", "ctx-agents", "ctx-mcp-servers"}:
        expect(page.locator("#ctx-control-bar .ctx-tier-switcher")).to_be_visible()


# ── Lists ───────────────────────────────────────────────────────────────────

LISTS = [
    ("ctx-overview", ".ctx-overview-grid", ".ctx-overview-stat"),
    ("ctx-global", ".ctx-global-rows", ".ctx-global-row"),
    ("ctx-projects", ".ctx-portal-rows", ".ctx-portal-row"),
    ("ctx-skills", ".ctx-scope-group", ".ctx-card"),
]


@pytest.mark.parametrize(("section", "box", "row"), LISTS, ids=[row[0] for row in LISTS])
def test_list_is_one_box_with_rows_inside(
    page: Page, mm_web_url: str, section: str, box: str, row: str
) -> None:
    _start(page, mm_web_url)
    _show(page, section)
    seen = page.evaluate(
        """([box, row]) => { const outer = [...document.querySelectorAll(box)].find(el => el.checkVisibility());
          const rows = [...outer.querySelectorAll(row)].filter(el => el.checkVisibility());
          const width = (el, side) => parseFloat(getComputedStyle(el)[`border${side}Width`]);
          return {box: ['Top', 'Right', 'Bottom', 'Left'].map(s => width(outer, s)),
                  lines: rows.map(el => width(el, 'Top')),
                  right: rows.map(el => width(el, 'Right')),
                  gaps: rows.slice(1).map((el, i) =>
                    el.getBoundingClientRect().top - rows[i].getBoundingClientRect().bottom)}; }""",
        [box, row],
    )
    count = len(seen["lines"])
    assert count > 1
    assert seen["box"] == [1, 1, 1, 1]
    assert seen["lines"] == [0] + [1] * (count - 1)
    assert set(seen["right"]) == {0}
    assert all(abs(gap) < 0.5 for gap in seen["gaps"])


SELECTED = [
    ("ctx-projects", ".ctx-portal-row", None),
    ("ctx-skills", ".ctx-card", ".ctx-card"),
    ("hooks-sync", ".hooks-rule-row", ".hooks-rule-row--synced"),
    ("hooks-sync", ".hooks-rule-row", ".hooks-rule-row--configured"),
    ("ctx-wiki", ".wiki-item", ".wiki-item"),
]


@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize(
    ("section", "row", "pick"), SELECTED, ids=[row[2] or row[0] for row in SELECTED]
)
def test_selected_row_has_a_neutral_tint_and_a_bar(
    page: Page, mm_web_url: str, section: str, row: str, pick: str | None, forced: bool
) -> None:
    if forced:
        page.emulate_media(forced_colors="active")
    _start(page, mm_web_url)
    _show(page, section)
    if pick:
        page.locator(f"#settings-{section} {pick}").first.click()
    page.mouse.move(2, 798)
    rows = page.evaluate(
        """sel => [...document.querySelectorAll(sel)].filter(el => el.checkVisibility()).map(el => {
          const cs = getComputedStyle(el), bar = getComputedStyle(el, '::before');
          return {on: /(^|[ -])active( |$)/.test(el.className), background: cs.backgroundColor,
                  bar: bar.content !== 'none', width: bar.width, ink: bar.backgroundColor,
                  tall: parseFloat(bar.height) > 8, clear: parseFloat(cs.paddingLeft) > 4}; })""",
        f"#settings-{section} {row}",
    )
    chosen = [row for row in rows if row["on"]]
    assert len(chosen) == 1 and len(rows) > 1
    assert (
        chosen[0]["bar"]
        and chosen[0]["tall"]
        and chosen[0]["clear"]
        and chosen[0]["width"] == "2px"
    )
    assert chosen[0]["ink"] == _token(page, "Highlight" if forced else "--accent")
    if not forced:
        assert chosen[0]["background"] == _token(page, "--fill")
    assert not any(row["bar"] for row in rows if not row["on"])


# ── "Stored in" and the Projects filter ─────────────────────────────────────

SEGMENTS = [
    ("ctx-skills", "#ctx-control-bar .ctx-tier-filter"),
    ("ctx-projects", ".ctx-portal-filter-group"),
]


def _segment(page: Page, track: str) -> list[dict[str, object]]:
    return page.evaluate(
        """track => { const box = document.querySelector(track), t = box.getBoundingClientRect();
          return [...box.querySelectorAll('button')].map(el => {
            const cs = getComputedStyle(el), r = el.getBoundingClientRect();
            return {active: el.classList.contains('active'), background: cs.backgroundColor,
                    border: cs.borderTopColor, color: cs.color, mono: /mono/i.test(cs.fontFamily),
                    height: r.height, inside: r.left >= t.left && r.right <= t.right
                      && r.top >= t.top && r.bottom <= t.bottom && t.right <= innerWidth}; }); }""",
        track,
    )


@pytest.mark.parametrize(("section", "track"), SEGMENTS, ids=["stored-in", "projects"])
@pytest.mark.parametrize(
    ("width", "height"), [(320, 44), (521, 44), (760, 44), (761, 28), (1280, 28)]
)
def test_segment_looks_like_the_others_and_fits(
    page: Page, mm_web_url: str, section: str, track: str, width: int, height: int
) -> None:
    _start(page, mm_web_url, width=width)
    _show(page, section)
    page.mouse.move(2, 798)
    rows = _segment(page, track)
    assert len(rows) > 2 and sum(bool(row["active"]) for row in rows) == 1
    assert {row["height"] for row in rows} == {height}
    assert all(row["inside"] and not row["mono"] for row in rows)
    for row in rows:
        paint = (row["background"], row["border"], row["color"])
        if row["active"]:
            assert paint == (
                _token(page, "--surface-raised"),
                _token(page, "--border-strong", "border-top-color"),
                _token(page, "--text", "color"),
            )
        else:
            assert paint == (TRANSPARENT, TRANSPARENT, _token(page, "--muted", "color"))


@pytest.mark.parametrize(("section", "track"), SEGMENTS, ids=["stored-in", "projects"])
def test_segment_selection_survives_forced_colors(
    page: Page, mm_web_url: str, section: str, track: str
) -> None:
    page.emulate_media(forced_colors="active")
    _start(page, mm_web_url)
    _show(page, section)
    rows = _segment(page, track)
    highlight = _token(page, "Highlight")
    assert sum(bool(row["active"]) for row in rows) == 1
    assert [row["background"] == highlight for row in rows] == [row["active"] for row in rows]


# ── The control bar ─────────────────────────────────────────────────────────


def test_control_bar_covers_what_scrolls_under_it(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    _show(page, "ctx-skills")
    page.set_viewport_size({"width": 1280, "height": 260})
    seen = page.evaluate(STUCK, [PANE, "#ctx-control-bar"])
    assert seen["scrolled"] > 40
    assert (seen["offset"], seen["opacity"], seen["covers"]) == (0, "1", True)
    background = page.locator("#ctx-control-bar").evaluate(
        "el => getComputedStyle(el).backgroundColor"
    )
    assert background == _token(page, "--bg")


@pytest.mark.parametrize("width", [320, 390, 760])
def test_control_bar_scrolls_away_on_a_narrow_screen(
    page: Page, mm_web_url: str, width: int
) -> None:
    _start(page, mm_web_url, width=width)
    _show(page, "ctx-skills")
    page.set_viewport_size({"width": width, "height": 400})
    above = page.evaluate(
        """pane => { const box = document.querySelector(pane), bar = document.getElementById('ctx-control-bar');
          box.scrollTop = bar.offsetHeight + 40;
          return [box.scrollTop, bar.getBoundingClientRect().bottom <= box.getBoundingClientRect().top]; }""",
        PANE,
    )
    assert above[0] > 40 and above[1]


# ── What a list box clips ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("section", "box"),
    [(section, box) for section, box, _ in LISTS],
    ids=[section for section, _, _ in LISTS],
)
def test_focus_ring_is_drawn_inside_the_box(
    page: Page, mm_web_url: str, section: str, box: str
) -> None:
    """The boxes clip at their rounded corners, so a ring outside them is lost."""
    _start(page, mm_web_url)
    _show(page, section)
    page.keyboard.press("Tab")  # from here on, focus is a keyboard focus
    rings = page.evaluate(
        """sel => { const box = [...document.querySelectorAll(sel)].find(el => el.checkVisibility());
          const clip = box.getBoundingClientRect();
          return [...box.querySelectorAll('button, summary, [tabindex="0"]')]
            .filter(el => el.checkVisibility() && !el.disabled).map(el => {
              el.focus({focusVisible: true});
              const cs = getComputedStyle(el), r = el.getBoundingClientRect();
              const out = parseFloat(cs.outlineOffset) + parseFloat(cs.outlineWidth);
              return {name: el.className, style: cs.outlineStyle, width: parseFloat(cs.outlineWidth),
                      inside: r.left - out >= clip.left && r.right + out <= clip.right
                        && r.top - out >= clip.top && r.bottom + out <= clip.bottom}; }); }""",
        box,
    )
    assert len(rings) > 0
    assert [r for r in rings if r["style"] == "none" or r["width"] < 2 or not r["inside"]] == []


def test_drop_mark_shows_inside_the_group_while_dragging(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    _show(page, "ctx-skills")
    page.locator(".ctx-list-show-all input").check()
    target = page.locator('.ctx-scope-group[data-scope-id="alpha"] > .ctx-scope-summary')
    expect(target).to_be_visible()
    page.locator('.ctx-card[draggable="true"]').first.hover()
    page.mouse.down()
    target.hover()
    target.hover()  # the first move only starts the drag
    expect(target).to_have_class(re.compile("ctx-drop-target--over"))
    style, width, offset = target.evaluate(
        "el => { const cs = getComputedStyle(el);"
        " return [cs.outlineStyle, parseFloat(cs.outlineWidth), parseFloat(cs.outlineOffset)]; }"
    )
    assert (style, width) == ("dashed", 2) and offset <= -width
    page.mouse.move(2, 798)
    page.mouse.up()
    expect(target).not_to_have_class(re.compile("ctx-drop-target--over"))


def test_deep_link_pulse_is_drawn_inside_the_group(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    page.goto(f"{mm_web_url}/?section=ctx-skills&artifact=triage-bug")
    page.evaluate("() => { activateTab('context-gateway'); switchSettingsSection('ctx-skills'); }")
    card = page.locator(".ctx-card--highlight")
    expect(card).to_have_attribute("data-name", "triage-bug")
    shadows = card.evaluate(
        "el => el.getAnimations().flatMap(a => a.effect.getKeyframes().map(k => k.boxShadow))"
    )
    assert len(shadows) == 3 and all("inset" in shadow for shadow in shadows)
    expect(card).to_have_count(0)


@pytest.mark.parametrize("forced", [False, True])
def test_bar_of_a_focused_card_stands_clear_of_the_ring(
    page: Page, mm_web_url: str, forced: bool
) -> None:
    if forced:
        page.emulate_media(forced_colors="active")
    _start(page, mm_web_url)
    _show(page, "ctx-skills")
    page.locator(".ctx-card").first.click()
    ring, bar = page.evaluate(
        """() => { const card = document.querySelector('.ctx-card.active');
          document.activeElement.blur(); card.focus({focusVisible: true});
          const cs = getComputedStyle(card);
          return [-parseFloat(cs.outlineOffset), parseFloat(getComputedStyle(card, '::before').left)]; }"""
    )
    assert ring == 2 and bar > ring


def test_first_shown_card_has_no_line_above_it(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    _show(page, "ctx-skills")
    lines = page.evaluate(
        """() => { const cards = [...document.querySelectorAll('.ctx-card')];
          const top = el => getComputedStyle(el).borderTopWidth;
          const before = cards.map(top); cards[0].hidden = true;
          return [before, top(cards[1])]; }"""
    )
    assert lines == [["0px", "1px"], "0px"]


# ── Counts, text and fit ────────────────────────────────────────────────────


@pytest.mark.parametrize("lang", ["en", "ko"])
def test_count_chip_names_its_kind_in_text(page: Page, mm_web_url: str, lang: str) -> None:
    _start(page, mm_web_url, lang=lang)
    _show(page, "ctx-projects")
    seen, names = page.evaluate(
        """() => { const row = document.querySelector('.ctx-portal-row');
          return [[...row.querySelectorAll('.ctx-portal-count')].map(el => ({
              text: el.textContent.replace(/\\s+/g, ' ').trim(),
              icon: el.querySelector('svg')?.getAttribute('aria-hidden')})),
            ['skills', 'commands', 'agents', 'mcp_servers'].map(k => t(`settings.nav.ctx_${k}`))]; }"""
    )
    counts = ["2", "1", "3", "4"]
    assert [row["text"] for row in seen] == [f"{n} {c}" for n, c in zip(names, counts, strict=True)]
    assert {row["icon"] for row in seen} == {"true"}
    if lang == "ko":
        assert names[0] != "Skills"
    # What a screen reader gets, which hidden text would not reach. Late replies
    # repaint the rows, and a snapshot of a replaced row is empty, so this retries.
    heard = " ".join(f"{name} {count}" for name, count in zip(names, counts, strict=True))
    expect(page.locator(".ctx-portal-counts").first).to_match_aria_snapshot(f"- text: {heard}")


def test_count_chip_shows_its_kind_without_the_icon_script(page: Page, mm_web_url: str) -> None:
    page.route("**/icons.js*", lambda route: route.abort())
    _start(page, mm_web_url)
    _show(page, "ctx-projects")
    chip = page.locator(".ctx-portal-count").first
    assert chip.locator("svg").count() == 0
    # The list replaces its rows while it opens, and a replaced span measures 0,
    # so each try looks the span up again.
    page.wait_for_function(
        """() => document.querySelector('.ctx-portal-count')?.querySelector('span')
              ?.getBoundingClientRect().width > 20""",
        timeout=5_000,
    )


@pytest.mark.parametrize("section", CONNECTIONS)
def test_text_is_never_tiny_or_shouted(page: Page, mm_web_url: str, section: str) -> None:
    _start(page, mm_web_url)
    _show(page, section)
    if section in {"ctx-wiki", "hooks-sync"}:
        page.locator(f"#settings-{section} :is(.wiki-item, .hooks-rule-row)").first.click()
        expect(
            page.locator(f"#settings-{section} :is(.wiki-diff, .hooks-rule-detail-inner)").first
        ).to_be_visible()
    seen = page.evaluate(
        """() => [...document.querySelectorAll('#tab-context-gateway *')].filter(el => el.checkVisibility()
              && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()))
            .map(el => { const cs = getComputedStyle(el);
              return [el.className || el.tagName, parseFloat(cs.fontSize), cs.textTransform]; })"""
    )
    assert len(seen) > 10
    assert [row for row in seen if row[1] < 10.99 or row[2] == "uppercase"] == []


@pytest.mark.parametrize("section", CONNECTIONS)
def test_nothing_runs_out_of_a_section(page: Page, mm_web_url: str, section: str) -> None:
    _start(page, mm_web_url)
    _show(page, section)
    if section == "ctx-wiki":
        page.locator(".wiki-item").first.click()
        expect(page.locator(".wiki-diff")).to_be_visible()
    spills = {}
    for width in (1280, 901, 761, 521, 390, 320):
        page.set_viewport_size({"width": width, "height": 800})
        found = page.evaluate(
            """pane => { const box = document.querySelector(pane);
              const edge = box.getBoundingClientRect().right - parseFloat(getComputedStyle(box).paddingRight);
              const out = [...box.querySelectorAll('*')].filter(el => el.checkVisibility()
                  && el.getBoundingClientRect().width > 1 && !el.closest('.wiki-diff, pre')
                  && el.getBoundingClientRect().right > edge + 0.5).map(el => el.id || el.className || el.tagName);
              if (box.scrollWidth > box.clientWidth) out.push(`pane +${box.scrollWidth - box.clientWidth}`);
              return out; }""",
            PANE,
        )
        if found:
            spills[width] = found
    assert spills == {}


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_badges_are_readable_on_a_selected_row(page: Page, mm_web_url: str, theme: str) -> None:
    _start(page, mm_web_url, theme=theme)
    _show(page, "ctx-skills")
    page.locator(".ctx-card").first.click()
    page.mouse.move(2, 798)
    colors = page.evaluate(
        """() => { const c = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
          const row = document.querySelector('.ctx-card.active');
          const paint = (...layers) => { for (const l of layers) { c.fillStyle = l; c.fillRect(0, 0, 1, 1); }
            const d = c.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2]]; };
          const bg = el => getComputedStyle(el).backgroundColor;
          const box = bg(row.closest('.ctx-scope-group'));
          return [...row.querySelectorAll('.badge-tier, .ctx-runtime-badge')].map(el => {
            const back = paint(box, bg(row), bg(el));
            return [el.className, paint(getComputedStyle(el).color), back]; }); }"""
    )
    assert len(colors) >= 4
    assert [name for name, text, back in colors if _contrast_ratio(text, back) < 4.5] == []


@pytest.mark.parametrize("lang", ["en", "ko"])
@pytest.mark.parametrize("state", ["missing_target", "missing_canonical", "out_of_sync"])
def test_simple_overview_keeps_its_buttons_inside_the_row(
    page: Page, mm_web_url: str, lang: str, state: str
) -> None:
    _start(page, mm_web_url, lang=lang)
    kind = {**KIND, "in_sync": 0, "out_of_sync": 0, state: 2}
    body = {**OVERVIEW, **{name: kind for name in ("skills", "commands", "agents", "mcp_servers")}}
    page.route("**/api/context/overview**", lambda route: route.fulfill(json=body))
    page.click('.tab-btn[data-tab="context-gateway"]')
    expect(page.locator(".ctx-simple-row").first).to_be_visible()
    for width in (1280, 521, 390, 320):
        page.set_viewport_size({"width": width, "height": 800})
        rows = page.evaluate(
            """() => [...document.querySelectorAll('.ctx-simple-row')].map(row => {
              const r = row.getBoundingClientRect(), pad = parseFloat(getComputedStyle(row).paddingRight);
              const status = row.querySelector('.ctx-simple-row-status');
              return {inside: [...row.children].every(el => { const b = el.getBoundingClientRect();
                        return b.left >= r.left + pad - 0.5 && b.right <= r.right - pad + 0.5; }),
                      whole: status.scrollWidth <= status.clientWidth + 1}; })"""
        )
        assert len(rows) == 5
        assert all(row["inside"] and row["whole"] for row in rows), (width, rows)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_missing_project_is_readable(page: Page, mm_web_url: str, theme: str) -> None:
    _start(page, mm_web_url, theme=theme)
    _show(page, "ctx-projects")
    opacity, edge, colors = page.evaluate(
        """() => { const c = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
          const row = document.querySelector('.ctx-portal-row--missing'), cs = getComputedStyle(row);
          const paint = (...layers) => { for (const l of layers) { c.fillStyle = l; c.fillRect(0, 0, 1, 1); }
            const d = c.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2]]; };
          const bg = el => getComputedStyle(el).backgroundColor, box = bg(row.parentElement);
          return [cs.opacity, cs.borderLeftStyle,
            ['.ctx-portal-label', '.ctx-portal-root', '.ctx-scope-badge'].map(s => row.querySelector(s))
              .map(el => [paint(getComputedStyle(el).color), paint(box, bg(row), bg(el))])]; }"""
    )
    assert (opacity, edge) == ("1", "dashed")
    assert all(_contrast_ratio(text, back) >= 4.5 for text, back in colors)


LONG = "a_name_without_any_place_to_break_it_" * 4


@pytest.mark.parametrize("width", [1280, 521, 320])
def test_long_names_wrap(page: Page, mm_web_url: str, width: int) -> None:
    """The list boxes clip, so what does not wrap cannot be read."""
    _start(page, mm_web_url)
    skills, library, scopes = (copy.deepcopy(body) for body in (SKILLS, GLOBAL, SCOPES))
    skills["skills"][0]["name"] = LONG
    library["pull_drift"]["rows"][0]["name"] = library["pull_drift"]["rows"][1]["reason"] = LONG  # type: ignore[index]
    scopes["scopes"][0]["label"] = LONG  # type: ignore[index]
    detail = {"name": LONG, "canonical_path": "x", "content": "a", "mtime_ns": "1", "files": []}
    for pattern, body in {
        "**/api/context/skills**": skills,
        "**/api/context/skills/*": detail,
        "**/api/context/status-global**": library,
        "**/api/context/projects**": scopes,
    }.items():
        page.route(pattern, lambda route, _request, body=body: route.fulfill(json=body))
    seen = {}
    for section, names in {
        "ctx-projects": [".ctx-portal-label"],
        "ctx-global": [".ctx-global-row-name", ".ctx-global-row-reason"],
        "ctx-skills": [".ctx-scope-summary-label", ".ctx-card-name", ".ctx-detail-name"],
    }.items():
        page.set_viewport_size({"width": 1280, "height": 800})
        _show(page, section)
        if section == "ctx-skills":
            page.locator(".ctx-card").first.click()
            expect(page.locator(".ctx-detail-name")).to_be_visible()
        page.set_viewport_size({"width": width, "height": 800})
        for name in names:
            seen[name] = page.evaluate(
                """name => { const el = [...document.querySelectorAll(name)].find(e => e.textContent.includes('a_name_'));
                  const text = document.createRange(); text.selectNodeContents(el);
                  const r = text.getBoundingClientRect(), edge = el.closest('.settings-content').getBoundingClientRect().right;
                  const beside = [...document.querySelectorAll('.ctx-detail-header-actions')].filter(e => e.checkVisibility())
                    .map(e => e.getBoundingClientRect())
                    .some(b => b.left < r.right && r.left < b.right && b.top < r.bottom && r.top < b.bottom);
                  return {fits: r.right <= edge, covered: name === '.ctx-detail-name' && beside}; }""",
                name,
            )
    assert seen == {name: {"fits": True, "covered": False} for name in seen}
    assert len(seen) == 6


def test_project_choice_gives_way_to_its_label(page: Page, mm_web_url: str) -> None:
    """A select is as wide as its longest option, so a long name shows this with any font."""
    _start(page, mm_web_url)
    scopes = copy.deepcopy(SCOPES)
    scopes["scopes"][1]["label"] = LONG  # type: ignore[index]
    page.route("**/api/context/projects**", lambda route: route.fulfill(json=scopes))
    _show(page, "ctx-skills")
    select = page.locator("#ctx-control-bar .ctx-project-select")
    expect(select.locator("option", has_text=LONG)).to_have_count(1)
    seen = {}
    for width in (1280, 521, 390, 320):
        page.set_viewport_size({"width": width, "height": 800})
        seen[width] = select.evaluate(
            """el => { const bar = el.closest('.ctx-control-bar').getBoundingClientRect();
              const box = el.getBoundingClientRect(), label = el.previousElementSibling;
              return {inside: box.right <= bar.right + 0.5, usable: box.width >= 80,
                      whole: label.scrollWidth <= label.clientWidth + 1}; }"""
        )
    assert seen == {width: {"inside": True, "usable": True, "whole": True} for width in seen}


@pytest.mark.parametrize("lang", ["en", "ko"])
@pytest.mark.parametrize("section", CONNECTIONS)
def test_closed_help_never_widens_the_pane(
    page: Page, mm_web_url: str, section: str, lang: str
) -> None:
    """Without runtimes the icon of that line moves right. Wide letters stand in for a wide font."""
    _start(page, mm_web_url, lang=lang)
    if section == "ctx-overview":
        body = {**OVERVIEW, "detected_runtimes": []}
        page.route("**/api/context/overview**", lambda route: route.fulfill(json=body))
    _show(page, section)
    seen = {}
    for spacing in ("0px", "1.5px"):
        page.add_style_tag(content=f"#tab-context-gateway * {{ letter-spacing: {spacing}; }}")
        for width in (1280, 901, 761, 760, 700, 560, 521, 390, 320):
            page.set_viewport_size({"width": width, "height": 800})
            seen[spacing, width] = page.evaluate(
                "pane => { const box = document.querySelector(pane);"
                " return box.scrollWidth - box.clientWidth; }",
                PANE,
            )
    assert {at: spill for at, spill in seen.items() if spill} == {}


def test_help_opens_on_hover_and_on_keyboard_focus(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    _show(page, "ctx-skills")
    tip = page.locator("#ctx-control-bar .help-tip")
    read = "el => { const pop = getComputedStyle(el, '::after'); return [pop.display, pop.visibility]; }"
    assert tip.evaluate(read) == ["none", "hidden"]
    tip.hover()
    assert tip.evaluate(read) == ["block", "visible"]
    page.mouse.move(2, 798)
    page.locator("#ctx-control-bar .ctx-project-select").focus()
    page.keyboard.press("Tab")
    expect(tip).to_be_focused()
    assert tip.evaluate(read) == ["block", "visible"]


def test_mcp_note_in_the_control_bar_is_quiet_and_wraps(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    _show(page, "ctx-mcp-servers")
    note = page.locator("#ctx-control-bar .ctx-mcp-scope-note")
    seen = note.evaluate("el => [getComputedStyle(el).color, getComputedStyle(el).whiteSpace]")
    assert seen == [_token(page, "--muted"), "normal"]


def test_shared_hints_and_diffs_keep_the_text_floor(page: Page, mm_web_url: str) -> None:
    _start(page, mm_web_url)
    _show(page, "ctx-skills")
    sizes = page.evaluate(
        """pane => Object.fromEntries(['empty-state-hint', 'diff-view', 'tier-fanout-annotation'].map(name => {
          const el = document.createElement('div'); el.className = name;
          document.querySelector(pane).append(el);
          return [name, parseFloat(getComputedStyle(el).fontSize)]; }))""",
        PANE,
    )
    assert {name: size for name, size in sizes.items() if size < 10.99} == {}
