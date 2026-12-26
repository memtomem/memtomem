"""The two-pane shell, the Settings sections and the overlays, measured in a browser.

Settings and Connections share one section menu and one header row. These
specs read computed styles and boxes: which marker shows the selected section,
that every section reads title, description, content, and that nothing runs out
of its pane on a narrow screen.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs
from .test_l5_btn_danger_contrast import _contrast_ratio, _disable_transitions

pytestmark = pytest.mark.browser

CREATED = "2026-12-20T03:00:00Z"
TRANSPARENT = "rgba(0, 0, 0, 0)"
CONFIG_SECTIONS = [
    "decay",
    "embedding",
    "indexing",
    "mmr",
    "namespace",
    "reranker",
    "search",
    "storage",
]
SETTINGS = [
    "config",
    "namespaces",
    "dedup",
    "decay",
    "export",
    "reset",
    "harness-sessions",
    "harness-search-runs",
    "harness-quality",
    "harness-scratch",
    "harness-procedures",
    "harness-health",
    "redaction",
]
CONNECTIONS = [
    "ctx-overview",
    "ctx-global",
    "ctx-projects",
    "ctx-skills",
    "ctx-commands",
    "ctx-agents",
    "ctx-mcp-servers",
    "hooks-sync",
    "ctx-wiki",
]
SECTIONS = [("settings", name) for name in SETTINGS] + [
    ("context-gateway", name) for name in CONNECTIONS
]
SECTION_IDS = [name for _, name in SECTIONS]
EVENT_TYPES = ["query", "add", "edit", "delete", "tool_call", "decision", "error"]


def _side(name: str, text: str) -> dict[str, object]:
    return {
        "id": name,
        "source_file": f"/notes/{name}.md",
        "start_line": 1,
        "end_line": 9,
        "content": text,
    }


REPLIES: dict[str, object] = {
    "**/api/config": {name: {"enabled": True, "limit": 10} for name in CONFIG_SECTIONS},
    "**/api/namespaces": {
        "namespaces": [
            {"namespace": name, "chunk_count": 3, "color": "", "description": "Provider notes"}
            for name in ("claude:web-app", "claude:api", "decisions", "meetings")
        ]
    },
    "**/api/sessions?**": {
        "sessions": [
            {
                "id": "session-1",
                "agent_id": "planner",
                "namespace": "default",
                "started_at": CREATED,
                "ended_at": None,
                "summary": "Release checklist",
            }
        ]
    },
    "**/api/sessions/*/events": {
        "events": [
            {"event_type": kind, "content": f"One {kind}.", "created_at": CREATED, "metadata": {}}
            for kind in EVENT_TYPES
        ]
    },
    "**/api/search/runs?**": {
        "runs": [
            {
                "run_id": "run-1",
                "created_at": CREATED,
                "query_text": "retry backoff",
                "origin": "web",
                "result_count": 3,
                "feedback_count": 1,
            }
        ]
    },
    "**/api/quality/cases": {
        "cases": [
            {
                "case_id": "case-1234",
                "name": "retry",
                "status": "active",
                "label_count": 2,
                "query_text": "retry backoff",
                "created_at": CREATED,
            }
        ]
    },
    "**/api/scratch": {
        "entries": [
            {"key": "build", "value": "51802", "session_id": None, "expires_at": None},
        ]
    },
    "**/api/procedures": {
        "procedures": [
            {"id": "proc-1234", "namespace": "default", "tags": ["release"], "content": "1. Tag"}
        ]
    },
    "**/api/eval": {
        "access_coverage": {"pct": 62, "accessed": 31, "total": 50},
        "tag_coverage": {"pct": 84, "tagged": 42, "total": 50},
        "dead_memories_pct": 12,
        "sessions": {"available": False},
        "working_memory": {"total": 4, "promoted": 1},
        "cross_references": 7,
        "top_accessed": [{"id": "abcd1234", "content": "Retry", "access_count": 9}],
        "namespace_distribution": [{"namespace": "default", "count": 30}],
    },
    "**/api/privacy/stats": {
        "outcomes": {"blocked": 3, "pass": 140},
        "by_tool": {"mem_add": {"blocked": 3, "pass": 100}},
    },
    "**/api/watchdog/status": {
        "enabled": True,
        "checks": {
            "orphans": {"status": "ok", "value": {"count": 0}, "tier": "heartbeat"},
            "wal_size": {"status": "warning", "value": {"mb": 212}, "tier": "diagnostic"},
        },
    },
    "**/api/dedup/candidates?**": {
        "candidates": [
            {
                "exact": True,
                "score": 1.0,
                "chunk_a": _side("first", "Retry with backoff and jitter. " * 8),
                "chunk_b": _side("a-second-file-with-a-long-name", "Retry with backoff. " * 8),
            }
        ],
        "total": 1,
    },
    "**/api/decay/scan?**": {"total_chunks": 13, "expired_chunks": 4},
}


def _boot(
    page: Page,
    url: str,
    *,
    width: int = 1280,
    height: int = 800,
    theme: str = "light",
    mode: str = "dev",
    lang: str = "en",
    simple: bool = False,
    config_section: str | None = None,
) -> None:
    """Open the app with every Settings section filled.

    ``mode`` and ``simple`` are independent switches, and each hides sections
    of its own, so both are always set.
    """
    page.set_viewport_size({"width": width, "height": height})
    seeds = {"m2m-theme": theme, "m2m-app-simple": "1" if simple else "0"}
    if config_section:
        seeds["m2m-config-section"] = config_section
    page.add_init_script(
        "try {"
        + "".join(f" localStorage.setItem('{key}', '{value}');" for key, value in seeds.items())
        + " } catch (e) {}"
    )
    install_default_stubs(page)
    page.route("**/api/system/ui-mode", lambda route: route.fulfill(json={"mode": mode}))
    for pattern, payload in REPLIES.items():
        page.route(pattern, lambda route, _request, body=payload: route.fulfill(json=body))
    goto_after_i18n_init(page, url, lang=lang)
    assert page.locator("html").get_attribute("data-theme") == theme
    _disable_transitions(page)


def _open(page: Page, tab: str, section: str) -> None:
    """Show a section, and prove that it is the one on screen."""
    page.click(f'.tab-btn[data-tab="{tab}"]')
    button = page.locator(f'#tab-{tab} .settings-nav-btn[data-section="{section}"]')
    if tab == "context-gateway" and not button.is_visible():
        page.click("#ctx-mode-toggle")  # the overview starts as the simple view
    if not button.is_visible():
        page.click(
            f'#tab-{tab} .settings-nav-group[data-group="{button.get_attribute("data-group")}"]'
        )
    button.click()
    expect(page.locator(f"#settings-{section}")).to_be_visible()
    if section == "config":
        expect(page.locator(".config-section-chip").first).to_be_visible()
    elif section == "dedup":
        page.click("#dedup-scan-btn")
        expect(page.locator(".dedup-row")).to_have_count(1)
    elif section == "decay":
        page.click("#decay-scan-btn")
        expect(page.locator("#decay-result")).to_be_visible()
    elif section == "namespaces":
        expect(page.locator(".ns-card").first).to_be_visible()
    elif section == "harness-sessions":
        page.click('#sessions-list button[data-action="session-events"], #sessions-list td button')
        expect(page.locator(".harness-event-filter")).to_be_visible()
    elif section in {"harness-search-runs", "harness-quality", "harness-scratch"}:
        expect(page.locator(f"#settings-{section} .harness-table").first).to_be_visible()
    elif section == "harness-health":
        expect(page.locator("#health-watchdog-report .health-card").first).to_be_visible()
    elif section == "redaction":
        expect(page.locator("#redaction-stats-report .health-card").first).to_be_visible()


def _token(page: Page, name: str, prop: str = "background-color") -> str:
    """The computed value of a token, or of a system color, on ``prop``."""
    return page.evaluate(
        """([name, prop]) => { const el = document.createElement('div');
            el.style.cssText = 'forced-color-adjust: none; border-style: solid';
            el.style.setProperty(prop, name.startsWith('--') ? `var(${name})` : name);
            document.body.append(el);
            const value = getComputedStyle(el).getPropertyValue(prop); el.remove(); return value; }""",
        [name, prop],
    )


# ── The section menu ────────────────────────────────────────────────────────


def _menu(page: Page, tab: str) -> list[dict[str, object]]:
    return page.evaluate(
        """tab => [...document.querySelectorAll(`#tab-${tab} .settings-nav-btn`)]
          .filter(el => el.checkVisibility()).map(el => {
            const cs = getComputedStyle(el), bar = getComputedStyle(el, '::after');
            return {active: el.classList.contains('active'), background: cs.backgroundColor,
                    color: cs.color, shadow: cs.boxShadow, bar: bar.content !== 'none',
                    barWidth: bar.width, barHeight: bar.height,
                    barInk: parseFloat(bar.width) * parseFloat(bar.height), barColor: bar.backgroundColor}; })""",
        tab,
    )


@pytest.mark.parametrize(
    ("tab", "section"), [("settings", "config"), ("context-gateway", "ctx-skills")]
)
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 520])
def test_menu_marks_the_section_with_a_neutral_tint_and_a_bar(
    page: Page, mm_web_url: str, tab: str, section: str, theme: str, width: int
) -> None:
    _boot(page, mm_web_url, theme=theme, width=width)
    _open(page, tab, section)
    page.mouse.move(width - 2, 798)
    rows = _menu(page, tab)
    active = [row for row in rows if row["active"]]
    assert len(active) == 1 and len(rows) > 1
    assert active[0]["background"] == _token(page, "--fill")
    assert active[0]["color"] == _token(page, "--text", "color")
    assert active[0]["shadow"] == "none"
    assert active[0]["bar"] and active[0]["barInk"] > 20
    assert active[0]["barColor"] == _token(page, "--accent")
    # Beside the label in the column, under it in the row of a phone.
    assert active[0]["barWidth" if width > 520 else "barHeight"] == "2px"
    for row in rows:
        if not row["active"]:
            assert (row["background"], row["bar"]) == (TRANSPARENT, False)


@pytest.mark.parametrize(
    ("tab", "section"), [("settings", "config"), ("context-gateway", "ctx-skills")]
)
@pytest.mark.parametrize("width", [1280, 520])
def test_menu_selection_survives_forced_colors(
    page: Page, mm_web_url: str, tab: str, section: str, width: int
) -> None:
    page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url, width=width)
    _open(page, tab, section)
    rows = _menu(page, tab)
    assert [row["barColor"] for row in rows if row["active"]] == [_token(page, "Highlight")]
    assert [row["bar"] and row["barInk"] > 20 for row in rows] == [row["active"] for row in rows]


# ── The header row ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("tab", "section"), SECTIONS, ids=SECTION_IDS)
def test_section_reads_title_then_description(
    page: Page, mm_web_url: str, tab: str, section: str
) -> None:
    _boot(page, mm_web_url)
    _open(page, tab, section)
    seen = page.evaluate(
        """id => { const root = document.getElementById(id);
          const header = root.querySelector(':scope > :is(.settings-page-header, .ctx-header, .ns-header, .hooks-sync-header, .harness-header)');
          const next = header?.nextElementSibling;
          const title = header?.querySelector('h2');
          const middle = el => { const r = el.getBoundingClientRect(); return (r.top + r.bottom) / 2; };
          return {titles: header ? header.querySelectorAll('h2').length : 0,
                  text: title?.textContent.trim() || '',
                  described: !!next && next.matches('p.settings-section-desc[data-i18n]'),
                  left: title ? title.getBoundingClientRect().left - root.getBoundingClientRect().left : null,
                  tools: header ? [...header.querySelectorAll('button')].filter(b => b.checkVisibility())
                      .every(b => Math.abs(middle(b) - middle(title)) < 12) : false}; }""",
        f"settings-{section}",
    )
    assert seen.pop("text")
    assert seen == {"titles": 1, "described": True, "left": 0, "tools": True}


@pytest.mark.parametrize(
    ("tab", "section", "align"),
    [
        ("context-gateway", "ctx-skills", "flex-start"),
        ("settings", "harness-scratch", "stretch"),
    ],
)
def test_header_row_takes_its_narrow_screen_alignment(
    page: Page, mm_web_url: str, tab: str, section: str, align: str
) -> None:
    _boot(page, mm_web_url, width=520)
    _open(page, tab, section)
    header = page.locator(f"#settings-{section} > :is(.ctx-header, .harness-header)")
    read = "el => { const cs = getComputedStyle(el); return [cs.alignItems, cs.marginBottom]; }"
    # Through a probe: Chromium may report flex-start under another name.
    align = _token(page, align, "align-items")
    assert header.evaluate(read) == [align, _token(page, "--space-1", "margin-bottom")]
    page.set_viewport_size({"width": 1280, "height": 800})
    assert header.evaluate(read) == ["center", _token(page, "--space-1", "margin-bottom")]


def test_smallest_text_is_raised_in_settings_only(page: Page, mm_web_url: str) -> None:
    """Connections shares the pane classes, and its content keeps its sizes."""
    _boot(page, mm_web_url)
    sizes = page.evaluate(
        """() => { const read = parent => ['btn-xs', 'muted-sm', 'help-tip', 'tab-help-bar-dismiss']
            .flatMap(name => { const el = document.createElement('span');
              el.className = name; parent.append(el);
              const out = [getComputedStyle(el).fontSize];
              if (name === 'help-tip') out.push(getComputedStyle(el, '::after').fontSize);
              el.remove(); return out; });
          const pane = tab => document.querySelector(`#tab-${tab} .settings-content`);
          return {shared: read(document.body), connections: read(pane('context-gateway')),
                  settings: read(pane('settings'))}; }"""
    )
    floor = _token(page, "--text-xs", "font-size")
    assert sizes["settings"] == [floor] * 5
    assert sizes["connections"] == sizes["shared"]
    assert sizes["shared"] != sizes["settings"]


def test_export_and_import_are_parts_of_one_section(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "settings", "export")
    headings = page.locator("#settings-export").locator("h2, h3").all()
    assert [
        (h.evaluate("el => el.tagName"), h.text_content()) for h in headings if h.is_visible()
    ] == [("H2", "Export / Import"), ("H3", "Export"), ("H3", "Import")]


# ── The segmented control: Config sections and session event types ──────────

SEGMENTS = [
    ("config", ".config-section-switcher", ".config-section-chip"),
    ("harness-sessions", ".harness-event-filter", "button"),
]


def _segment(page: Page, track: str, item: str) -> list[dict[str, object]]:
    return page.evaluate(
        """([track, item]) => { const box = document.querySelector(track).getBoundingClientRect();
          return [...document.querySelectorAll(`${track} ${item}`)].map(el => {
            const cs = getComputedStyle(el), r = el.getBoundingClientRect();
            return {active: el.classList.contains('active'), background: cs.backgroundColor,
                    border: cs.borderTopColor, color: cs.color, height: r.height,
                    box: [r.x, r.y, r.width, r.height],
                    inside: r.left >= box.left && r.right <= box.right + 0.5
                            && r.top >= box.top && r.bottom <= box.bottom + 0.5}; }); }""",
        [track, item],
    )


@pytest.mark.parametrize(("section", "track", "item"), SEGMENTS, ids=["config", "events"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_segment_paints_the_selected_item_and_moves_none(
    page: Page, mm_web_url: str, section: str, track: str, item: str, theme: str
) -> None:
    _boot(page, mm_web_url, theme=theme)
    _open(page, "settings", section)
    page.locator(f"{track} {item}").nth(1).click()
    page.mouse.move(2, 798)
    before = _segment(page, track, item)
    page.locator(f"{track} {item}").nth(2).click()
    page.mouse.move(2, 798)
    after = _segment(page, track, item)
    assert [row["active"] for row in after] == [i == 2 for i in range(len(after))]
    assert [row["box"] for row in before] == [row["box"] for row in after]
    chosen = (
        _token(page, "--surface-raised"),
        _token(page, "--border-strong", "border-top-color"),
        _token(page, "--text", "color"),
    )
    for row in after:
        paint = (row["background"], row["border"], row["color"])
        assert paint == (
            chosen
            if row["active"]
            else (TRANSPARENT, TRANSPARENT, _token(page, "--muted", "color"))
        )


@pytest.mark.parametrize(("section", "track", "item"), SEGMENTS, ids=["config", "events"])
@pytest.mark.parametrize(
    ("width", "height"), [(320, 44), (521, 44), (760, 44), (761, 28), (1280, 28)]
)
def test_segment_wraps_so_that_every_item_shows(
    page: Page, mm_web_url: str, section: str, track: str, item: str, width: int, height: int
) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "settings", section)
    page.locator(f"{track} {item}").last.click()
    rows = _segment(page, track, item)
    assert len(rows) > 6 and rows[-1]["active"]
    assert {row["height"] for row in rows} == {height}
    assert all(row["inside"] for row in rows)


@pytest.mark.parametrize(("section", "track", "item"), SEGMENTS, ids=["config", "events"])
def test_segment_selection_survives_forced_colors(
    page: Page, mm_web_url: str, section: str, track: str, item: str
) -> None:
    page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url)
    _open(page, "settings", section)
    rows = _segment(page, track, item)
    highlight = _token(page, "Highlight")
    assert [row["background"] == highlight for row in rows] == [row["active"] for row in rows]
    assert sum(row["active"] for row in rows) == 1


def test_restored_config_section_is_in_sight_on_a_phone(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url, width=390, height=844, config_section="storage")
    _open(page, "settings", "config")
    chip = page.locator(".config-section-chip.active")
    assert chip.get_attribute("data-section") == "storage"
    expect(chip).to_be_visible()
    # Both boxes in one read: the config reply can redraw the chips in between.
    box, pane = page.evaluate(
        """() => ['.config-section-chip.active', '#tab-settings .settings-content']
              .map(sel => document.querySelector(sel).getBoundingClientRect().toJSON())"""
    )
    assert box["width"] and pane["width"]
    assert pane["x"] <= box["x"] and box["x"] + box["width"] <= pane["x"] + pane["width"]
    assert pane["y"] <= box["y"] and box["y"] + box["height"] <= min(
        pane["y"] + pane["height"], 844
    )
    assert page.locator("#tab-settings .settings-content").evaluate("el => el.scrollTop") == 0


STUCK = """([pane, bar]) => { const box = document.querySelector(pane);
  const el = document.querySelector(bar); box.scrollTop = 150;
  const r = el.getBoundingClientRect(), edge = box.getBoundingClientRect(), cs = getComputedStyle(el);
  const covers = [0.1, 0.5, 0.9].every(at => {
    const hit = document.elementFromPoint(r.left + r.width * at, r.bottom - 3); return el.contains(hit); });
  return {scrolled: box.scrollTop, offset: r.top - edge.top, opacity: cs.opacity, covers}; }"""


@pytest.mark.parametrize("width", [761, 1000, 1280])
def test_config_toolbar_sticks_and_covers_what_scrolls_under_it(
    page: Page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width, height=500)
    _open(page, "settings", "config")
    page.locator('.config-section-chip[data-section="__all__"]').click()
    seen = page.evaluate(STUCK, ["#tab-settings .settings-content", "#config-browser"])
    assert seen == {"scrolled": 150, "offset": 0, "opacity": "1", "covers": True}
    background = page.locator("#config-browser").evaluate(
        "el => getComputedStyle(el).backgroundColor"
    )
    assert background == _token(page, "--bg")


@pytest.mark.parametrize(("width", "height"), [(320, 360), (390, 500), (521, 500), (760, 500)])
def test_config_toolbar_scrolls_away_on_a_narrow_screen(
    page: Page, mm_web_url: str, width: int, height: int
) -> None:
    """Its sections take several lines here, up to half the pane, so it must not stay stuck."""
    _boot(page, mm_web_url, width=width, height=height)
    _open(page, "settings", "config")
    page.locator('.config-section-chip[data-section="__all__"]').click()
    seen = page.evaluate(
        """() => { const pane = document.querySelector('#tab-settings .settings-content');
          const bar = document.getElementById('config-browser');
          pane.scrollTop = bar.offsetHeight + 60;
          const edge = pane.getBoundingClientRect().top;
          const field = [...document.querySelectorAll('#config-content input')]
            .find(el => el.checkVisibility() && el.getBoundingClientRect().top > edge);
          field.scrollIntoView({block: 'start'});
          const r = field.getBoundingClientRect();
          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return {above: bar.getBoundingClientRect().bottom <= edge,
                  reachable: hit === field || !!hit?.closest('label')?.contains(field)}; }"""
    )
    assert seen == {"above": True, "reachable": True}


@pytest.mark.parametrize("lang", ["en", "ko"])
@pytest.mark.parametrize("width", [961, 1100, 1280])
def test_config_guide_clears_the_stuck_toolbar(
    page: Page, mm_web_url: str, width: int, lang: str
) -> None:
    _boot(page, mm_web_url, width=width, height=600, lang=lang)
    _open(page, "settings", "config")
    page.locator('.config-section-chip[data-section="__all__"]').click()
    stops = page.evaluate(
        """() => { const pane = document.querySelector('#tab-settings .settings-content');
          const box = id => document.getElementById(id).getBoundingClientRect();
          return [300, 420].map(top => { pane.scrollTop = top;
            const guide = box('config-guide'), view = pane.getBoundingClientRect();
            return {scrolled: pane.scrollTop, top: guide.top,
                    clear: guide.top >= box('config-browser').bottom,
                    seen: guide.top < view.bottom && guide.bottom > view.top}; }); }"""
    )
    assert [stop["scrolled"] for stop in stops] == [300, 420]
    assert all(stop["clear"] and stop["seen"] for stop in stops)
    # The same place at both offsets: the guide is stuck, not scrolling by.
    assert stops[0]["top"] == pytest.approx(stops[1]["top"], abs=0.5)


@pytest.mark.parametrize("width", [390, 1280])
def test_connections_control_bar_sticks_to_the_top_of_the_pane(
    page: Page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "context-gateway", "ctx-skills")
    # Short enough for the empty list to scroll.
    page.set_viewport_size({"width": width, "height": 260})
    seen = page.evaluate(STUCK, ["#tab-context-gateway .settings-content", "#ctx-control-bar"])
    assert seen["scrolled"] > 40
    assert seen["offset"] == 0


# ── What fits, and how small text gets ──────────────────────────────────────


@pytest.mark.parametrize("section", SETTINGS)
def test_nothing_runs_out_of_a_section(page: Page, mm_web_url: str, section: str) -> None:
    """At every width. Tables scroll in a box of their own."""
    _boot(page, mm_web_url)
    _open(page, "settings", section)
    spills = {}
    for width in (1280, 901, 761, 521, 390, 320):
        page.set_viewport_size({"width": width, "height": 800})
        found = page.evaluate(
            """() => { const pane = document.querySelector('#tab-settings .settings-content');
              const edge = pane.getBoundingClientRect().right
                         - parseFloat(getComputedStyle(pane).paddingRight);
              const scrolls = el => { for (let n = el; n !== pane; n = n.parentElement)
                  if (n.matches('.harness-list, .harness-health, .harness-events')) return true;
                return false; };
              const out = [...pane.querySelectorAll('*')].filter(el => el.checkVisibility()
                  && el.getBoundingClientRect().width > 1 && !scrolls(el)
                  && el.getBoundingClientRect().right > edge + 0.5)
                .map(el => el.id || el.className || el.tagName);
              if (pane.scrollWidth > pane.clientWidth) out.push(`pane +${pane.scrollWidth - pane.clientWidth}`);
              return out; }"""
        )
        if found:
            spills[width] = found
    assert spills == {}


@pytest.mark.parametrize("width", [390, 1280])
def test_threshold_tip_is_readable_and_widens_nothing(
    page: Page, mm_web_url: str, width: int
) -> None:
    _boot(page, mm_web_url, width=width)
    _open(page, "settings", "dedup")
    page.locator("#dedup-threshold").focus()
    page.keyboard.press("Shift+Tab")  # a keyboard focus, which is what opens the tip
    expect(page.locator(".dedup-params .help-tip")).to_be_focused()
    seen = page.evaluate(
        """() => { const tip = document.querySelector('.dedup-params .help-tip');
          const pop = getComputedStyle(tip, '::after');
          let from = tip; while (getComputedStyle(from).position === 'static') from = from.parentElement;
          const r = from.getBoundingClientRect();
          const m = new DOMMatrix(pop.transform === 'none' ? undefined : pop.transform);
          const left = r.left + parseFloat(pop.left) + m.e;
          const pane = document.querySelector('#tab-settings .settings-content');
          const top = r.top + parseFloat(pop.top);
          return {shown: pop.visibility, opacity: pop.opacity,
                  below: top >= 0 && top + parseFloat(pop.height) <= innerHeight, left: left >= 0,
                  right: left + parseFloat(pop.width) <= innerWidth,
                  spill: pane.scrollWidth - pane.clientWidth}; }"""
    )
    assert seen == {
        "shown": "visible",
        "opacity": "1",
        "below": True,
        "left": True,
        "right": True,
        "spill": 0,
    }


@pytest.mark.parametrize("section", SETTINGS)
def test_text_is_never_tiny_or_shouted(page: Page, mm_web_url: str, section: str) -> None:
    _boot(page, mm_web_url)
    _open(page, "settings", section)
    seen = page.evaluate(
        """() => [...document.querySelectorAll('#tab-settings *')].filter(el => el.checkVisibility()
              && [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim()))
            .map(el => { const cs = getComputedStyle(el);
              return [el.className || el.tagName, parseFloat(cs.fontSize), cs.textTransform]; })"""
    )
    assert len(seen) > 10
    assert [row for row in seen if row[1] < 10.99 or row[2] == "uppercase"] == []


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_namespace_rows_have_a_quiet_delete(page: Page, mm_web_url: str, theme: str) -> None:
    """A filled red button on every row drew the eye before the names did."""
    _boot(page, mm_web_url, theme=theme)
    _open(page, "settings", "namespaces")
    page.mouse.move(2, 798)
    delete, other = page.evaluate(
        """() => { const row = document.querySelector('.ns-card .ns-actions');
          return [row.querySelector('.btn-danger'), row.querySelector('button')].map(el => {
            const cs = getComputedStyle(el); return [cs.color, cs.backgroundColor]; }); }"""
    )
    assert delete == [_token(page, "--danger", "color"), other[1]]


# ── Overlays ────────────────────────────────────────────────────────────────


def test_dialogs_share_one_corner_shadow_and_title_colour(page: Page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    seen = page.evaluate(
        """() => [...document.querySelectorAll('.modal-overlay')].map(overlay => {
              overlay.hidden = false; const box = overlay.firstElementChild, cs = getComputedStyle(box);
              const title = overlay.querySelector('.modal-title');
              const row = [cs.borderTopLeftRadius, cs.boxShadow, title && getComputedStyle(title).color];
              overlay.hidden = true; return row; })"""
    )
    corner = _token(page, "--radius-lg", "border-top-left-radius")
    shadow = _token(page, "--shadow-md", "box-shadow")
    text = _token(page, "--text", "color")
    assert len(seen) == 14
    assert {tuple(row[:2]) for row in seen} == {(corner, shadow)}
    titles = [row[2] for row in seen if row[2]]
    assert titles and set(titles) == {text}


@pytest.mark.parametrize("forced", [False, True])
def test_palette_marks_the_active_command(page: Page, mm_web_url: str, forced: bool) -> None:
    if forced:
        page.emulate_media(forced_colors="active")
    _boot(page, mm_web_url)
    page.click("#cmd-palette-trigger")
    expect(page.locator(".cmd-item.cmd-active")).to_have_count(1)
    page.mouse.move(2, 798)
    active, other = page.evaluate(
        """() => ['.cmd-item.cmd-active', '.cmd-item:not(.cmd-active)'].map(sel =>
              getComputedStyle(document.querySelector(sel)).backgroundColor)"""
    )
    assert active == _token(page, "Highlight" if forced else "--fill")
    assert active != other


# ── Behaviour the redesign must not change ──────────────────────────────────


DEV_ONLY = {name for name in SETTINGS if name.startswith("harness-")} | {"redaction"}
ADVANCED_ONLY = {"dedup", "decay", "export"}


@pytest.mark.parametrize("simple", [False, True])
@pytest.mark.parametrize("mode", ["prod", "dev"])
def test_sections_stay_hidden_where_the_mode_hides_them(
    page: Page, mm_web_url: str, mode: str, simple: bool
) -> None:
    _boot(page, mm_web_url, mode=mode, simple=simple)
    page.click('.tab-btn[data-tab="settings"]')
    # A folded group hides its sections in every mode, so open them all.
    for name in ("runtime", "data"):
        group = page.locator(f'#tab-settings .settings-nav-group[data-group="{name}"]')
        if group.is_visible() and group.get_attribute("aria-expanded") == "false":
            group.click()
    shown = page.evaluate(
        """() => [...document.querySelectorAll('#tab-settings .settings-nav-btn')]
              .filter(el => el.checkVisibility()).map(el => el.dataset.section)"""
    )
    hidden = (DEV_ONLY if mode == "prod" else set()) | (ADVANCED_ONLY if simple else set())
    assert set(shown) == set(SETTINGS) - hidden
    assert len(shown) == len(set(shown))


@pytest.mark.parametrize("lang", ["en", "ko"])
def test_import_mapping_labels_are_sentence_case_body_text(
    page: Page, mm_web_url: str, lang: str
) -> None:
    """The row is built by script, so the static label checks do not reach it (#4487)."""
    _boot(page, mm_web_url, lang=lang)
    _open(page, "settings", "export")
    page.locator("#settings-export details summary").first.click()
    page.click("#imp-map-add")
    labels = page.locator(".imp-map-row .field-label")
    expect(labels).to_have_count(2)
    seen = labels.evaluate_all(
        "els => els.map(el => { const cs = getComputedStyle(el); return [cs.textTransform, cs.fontSize]; })"
    )
    assert seen == [["none", _token(page, "--text-base", "font-size")]] * 2


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_menu_text_is_readable_on_its_tint(page: Page, mm_web_url: str, theme: str) -> None:
    _boot(page, mm_web_url, theme=theme)
    _open(page, "settings", "config")
    colors = page.evaluate(
        """() => { const c = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
          const nav = document.querySelector('#tab-settings .settings-nav');
          const btn = nav.querySelector('.settings-nav-btn.active');
          const paint = (...layers) => { for (const l of layers) { c.fillStyle = l; c.fillRect(0, 0, 1, 1); }
            const d = c.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2]]; };
          const back = paint(getComputedStyle(nav).backgroundColor, getComputedStyle(btn).backgroundColor);
          return ['.nav-label', '.nav-sub'].map(s =>
            [paint(getComputedStyle(btn.querySelector(s)).color), back]); }"""
    )
    for text, back in colors:
        assert _contrast_ratio(text, back) >= 4.5
