"""axe-core WCAG 2.2 AA gate for every prod tab, in light and dark theme.

``test_ui_smoke_matrix`` runs axe once, on whatever tab the walk ends on, and
only fails on serious/critical findings. axe skips hidden elements, so that scan
never sees the panels the walk already left. This gate activates each top-level
tab against the same populated stubs and scans it in both themes, at every
impact level.

Violations that existed when the gate was added are listed in
``KNOWN_VIOLATIONS`` instead of being ignored by rule. The comparison is exact
in both directions:

* a violation not in the list fails the test (a regression);
* a listed violation that no longer occurs also fails the test, so the entry is
  deleted in the same PR as the fix and cannot hide a later regression.

Each entry is ``(tab, rule id, axe target selector)``. When a markup change
only renames a selector, update the entry; the failure message prints the new
one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .conftest import goto_after_i18n_init
from .test_ui_smoke_matrix import _install_smoke_stubs

pytestmark = pytest.mark.browser

PROD_TABS = (
    "home",
    "search",
    "sources",
    "context-gateway",
    "index",
    "tags",
    "timeline",
    "settings",
)

AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]

_NESTED_BUTTON = (
    "Button inside a button in the Sources group header. The fix is in progress in "
    "a separate PR; delete this entry in that PR."
)
_CONTRAST = (
    "Contrast below 4.5:1 that the per-tab scan found when this gate was added. "
    "Delete the entry in the PR that fixes the colour."
)

Violation = tuple[str, str, str]

KNOWN_VIOLATIONS: dict[str, dict[Violation, str]] = {
    "light": {
        ("home", "color-contrast", ".home-source-row1 > .badge-blue.badge"): _CONTRAST,
        ("sources", "color-contrast", ".source-item-excerpt"): _CONTRAST,
        ("sources", "color-contrast", ".chunks-browser-header > .badge-blue.badge"): _CONTRAST,
        ("sources", "nested-interactive", ".source-group-header"): _NESTED_BUTTON,
        ("tags", "color-contrast", "#tags-cloud-btn"): _CONTRAST,
        ("tags", "color-contrast", 'button[data-sort="count-desc"]'): _CONTRAST,
        ("tags", "color-contrast", '#tags-stats > span[title="smoke"]'): _CONTRAST,
        ("tags", "color-contrast", ".tag-cloud-item"): _CONTRAST,
    },
    "dark": {
        ("sources", "color-contrast", ".source-item-excerpt"): _CONTRAST,
        ("sources", "color-contrast", ".view-mode-btn.active"): _CONTRAST,
        ("sources", "nested-interactive", ".source-group-header"): _NESTED_BUTTON,
    },
}

_AXE_SOURCE = Path(__file__).with_name("vendor") / "axe.min.js"


def _wait_for_dom_to_settle(page, quiet_ms: int = 300, timeout_ms: int = 5_000) -> None:
    """Wait until the DOM has not changed for ``quiet_ms``.

    The stubbed API answers at once, but each tab renders its lists after
    several chained fetches, so ``networkidle`` alone returns before the rows
    that axe has to see exist.
    """
    settled = page.evaluate(
        """([quietMs, timeoutMs]) => new Promise(resolve => {
              let timer;
              const done = ok => { observer.disconnect(); clearTimeout(timer); resolve(ok); };
              const observer = new MutationObserver(() => {
                clearTimeout(timer);
                timer = setTimeout(() => done(true), quietMs);
              });
              observer.observe(document.body, {
                subtree: true, childList: true, attributes: true, characterData: true,
              });
              timer = setTimeout(() => done(true), quietMs);
              setTimeout(() => done(false), timeoutMs);
            })""",
        [quiet_ms, timeout_ms],
    )
    assert settled, f"DOM kept changing for {timeout_ms} ms"


def _scan(page) -> list[dict]:
    return page.evaluate(
        """async (tags) => (await axe.run(document, {
              resultTypes: ['violations'],
              runOnly: { type: 'tag', values: tags },
            })).violations.map(v => ({
              id: v.id,
              impact: v.impact,
              nodes: v.nodes.map(n => ({
                target: n.target.join(' '),
                summary: n.failureSummary,
              })),
            }))""",
        AXE_TAGS,
    )


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_prod_tabs_have_no_new_axe_violations(page, mm_web_url: str, theme: str) -> None:
    page.set_viewport_size({"width": 1440, "height": 1000})
    # Transitions would let axe sample a colour mid-fade; the app's CSS drops
    # them under reduced motion (test_reduced_motion_css.py).
    page.emulate_media(reduced_motion="reduce")
    page.add_init_script(f"try {{ localStorage.setItem('m2m-theme', '{theme}'); }} catch (e) {{}}")
    _install_smoke_stubs(page, "prod")
    goto_after_i18n_init(page, mm_web_url, lang="en")
    assert page.locator("html").get_attribute("data-theme") == theme
    # ``page.evaluate`` rather than ``add_script_tag``: the app's CSP blocks
    # inline script tags, and CDP evaluation is exempt from it.
    page.evaluate(f"() => {{ {_AXE_SOURCE.read_text(encoding='utf-8')} }}")

    found: dict[Violation, str] = {}
    for tab in PROD_TABS:
        page.locator(f'.tab-btn[data-tab="{tab}"]').click()
        page.wait_for_function(
            "tab => document.querySelector('.tab-btn.active')?.dataset.tab === tab",
            arg=tab,
        )
        page.wait_for_load_state("networkidle")
        _wait_for_dom_to_settle(page)
        for violation in _scan(page):
            for node in violation["nodes"]:
                key = (tab, violation["id"], node["target"])
                found[key] = f"{violation['impact']}: {node['summary']}"

    known = KNOWN_VIOLATIONS[theme]
    new = {key: detail for key, detail in found.items() if key not in known}
    fixed = sorted(key for key in known if key not in found)
    assert not new and not fixed, json.dumps(
        {
            "new violations (fix them, or list them in KNOWN_VIOLATIONS with a reason)": [
                {"tab": k[0], "rule": k[1], "target": k[2], "detail": d} for k, d in new.items()
            ],
            "fixed (delete these entries from KNOWN_VIOLATIONS)": [
                {"tab": k[0], "rule": k[1], "target": k[2]} for k in fixed
            ],
        },
        indent=2,
    )
