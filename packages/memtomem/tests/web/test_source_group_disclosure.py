"""Browser tests: the Sources folder group header nests no controls.

The group used to be a ``<details>`` whose ``<summary>`` also held the Open /
Reindex / Remove buttons: interactive content inside a button, the one axe
``nested-interactive`` (WCAG 4.1.2) violation left after #4129. The header is
now a row with a toggle button beside the actions. These specs pin that axe
is clean on the tree, that the toggle carries the disclosure state, and that
the actions stay reachable, and never toggle the group, when it is collapsed.
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.browser

_DIR = "/tmp/mm-nested/mem"
_FILE = f"{_DIR}/note.md"
_GROUP = f'#sources-list .source-group[data-dir="{_DIR}"]'


def _payload(url: str) -> dict[str, object]:
    path = urlparse(url).path
    if path == "/api/system/ui-mode":
        return {"mode": "prod"}
    if path == "/api/system/model-readiness":
        return {"ready": True}
    if path == "/api/config":
        return {"indexing": {"memory_dirs": [_DIR, "/tmp/mm-nested/other"]}}
    if path == "/api/memory-dirs/status":
        return {
            "dirs": [
                {
                    "path": _DIR,
                    "exists": True,
                    "provider": "user",
                    "category": "user",
                    "kind": "general",
                    "file_count": 1,
                    "source_file_count": 1,
                    "chunk_count": 1,
                    "tier": "user",
                }
            ]
        }
    if path == "/api/sources":
        source = {
            "path": _FILE,
            "chunk_count": 1,
            "last_indexed_at": "2026-12-01T00:00:00Z",
            "file_size": 64,
            "namespaces": ["default"],
            "avg_tokens": 10,
            "min_tokens": 10,
            "max_tokens": 10,
            "memory_dir": _DIR,
            "kind": "general",
            "target_scope": "user",
            "title": None,
            "excerpt": None,
            "ai_summary": None,
            "ai_summary_language": None,
        }
        return {"sources": [source], "total": 1, "offset": 0, "limit": 10000}
    return {}


def _open_sources_tab(page, base_url: str) -> None:
    page.route(
        "**/api/**",
        lambda r: r.fulfill(
            status=200, content_type="application/json", body=json.dumps(_payload(r.request.url))
        ),
    )
    page.goto(base_url, wait_until="domcontentloaded")
    page.locator('.tab-btn[data-tab="sources"]').click()
    page.wait_for_selector(f"{_GROUP} .source-item", state="attached", timeout=5_000)


def _state(page) -> dict[str, object]:
    return page.evaluate(
        """sel => {
          const g = document.querySelector(sel);
          const toggle = g.querySelector(':scope > .source-group-header > .source-group-toggle');
          const item = g.querySelector('.source-item');
          return {
            open: g.open,
            expanded: toggle.getAttribute('aria-expanded'),
            itemVisible: !!item && item.checkVisibility(),
            actions: [...g.querySelectorAll('.source-group-actions button')]
              .map(b => b.checkVisibility({ visibilityProperty: true })),
          };
        }""",
        _GROUP,
    )


def test_sources_tree_has_no_nested_interactive(page, mm_web_url: str) -> None:
    _open_sources_tab(page, mm_web_url)
    axe_source = (Path(__file__).with_name("vendor") / "axe.min.js").read_text(encoding="utf-8")
    page.evaluate(f"() => {{ {axe_source} }}")

    violations = page.evaluate(
        """async () => (await axe.run('#sources-list', {
              resultTypes: ['violations'],
              runOnly: { type: 'rule', values: ['nested-interactive', 'button-name',
                                                'aria-allowed-attr', 'aria-valid-attr-value'] },
            })).violations.map(v => ({ id: v.id, nodes: v.nodes.map(n => n.target) }))"""
    )

    assert violations == []
    # No control lives inside the toggle, and the toggle is the header's only
    # button outside the actions.
    assert page.evaluate(
        """sel => {
          const header = document.querySelector(sel + ' > .source-group-header');
          const toggle = header.querySelector('.source-group-toggle');
          return toggle.tagName === 'BUTTON'
            && !toggle.querySelector('button, a, input, select, textarea, [tabindex]')
            && !header.closest('summary');
        }""",
        _GROUP,
    )


def test_toggle_collapses_and_actions_stay_reachable(page, mm_web_url: str) -> None:
    _open_sources_tab(page, mm_web_url)
    toggle = page.locator(f"{_GROUP} .source-group-toggle")
    if not _state(page)["open"]:
        toggle.click()
    assert _state(page) == {
        "open": True,
        "expanded": "true",
        "itemVisible": True,
        "actions": [True, True, True],
    }

    toggle.click()
    collapsed = _state(page)
    assert collapsed["open"] is False
    assert collapsed["expanded"] == "false"
    assert collapsed["itemVisible"] is False
    # Collapsing hides the files only: Open / Reindex / Remove stay rendered
    # (opacity aside, which the hover reveal owns).
    assert collapsed["actions"] == [True, True, True]

    # Tab from the toggle lands on the first action, then the keyboard
    # toggles the group back open.
    toggle.focus()
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement.closest('.source-group-actions') !== null")
    toggle.focus()
    page.keyboard.press("Enter")
    assert _state(page)["open"] is True


def test_action_click_does_not_toggle_group(page, mm_web_url: str) -> None:
    _open_sources_tab(page, mm_web_url)
    page.evaluate("() => { window.mdOpenOne = () => {}; }")
    before = _state(page)["open"]

    page.locator(f"{_GROUP} .source-group-actions button").first.click(force=True)

    assert _state(page)["open"] is before
