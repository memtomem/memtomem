"""Accessible names, landmarks and widget states that axe-core flagged.

An axe-core 4 scan of every prod tab (light and dark theme) reported these as
WCAG 2.2 AA violations. Each test pins one fix against a real browser so a
markup refactor cannot quietly reintroduce it:

* the main tab row sits inside a ``<nav>`` landmark (``role="tablist"`` on the
  ``<nav>`` itself erased the landmark);
* controls whose visible text differs from their ``aria-label`` now have a
  name that starts with, or equals, the visible text (WCAG 2.5.3);
* the focusable results divider reports its range and value;
* config inputs are named by their row label;
* the sources filter has a real label, not just a ``title``.
"""

from __future__ import annotations

import json

import pytest

from .conftest import install_default_stubs

pytestmark = pytest.mark.browser


def _boot(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.goto(mm_web_url)
    page.wait_for_selector(".tab-nav .tab-btn", timeout=5_000)
    page.wait_for_function("() => document.getElementById('lang-toggle')?.textContent === 'EN'")


def test_tab_row_is_inside_a_navigation_landmark(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    nav = page.get_by_role("navigation", name="Main navigation")
    assert nav.count() == 1
    assert nav.get_by_role("tablist").count() == 1
    # ``display: contents`` keeps the wrapper out of the layout.
    assert (
        page.evaluate("() => getComputedStyle(document.querySelector('.tab-nav-landmark')).display")
        == "contents"
    )


def test_names_start_with_visible_text(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    assert page.get_by_role("button", name="EN, Switch language").count() == 1
    # Visible-text buttons carry no overriding aria-label.
    for btn_id in ("home-search-btn", "home-index-btn", "home-reindex-btn", "cmd-palette-trigger"):
        assert page.get_attribute(f"#{btn_id}", "aria-label") is None, btn_id


def test_lang_toggle_name_follows_language(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.click("#lang-toggle")
    page.wait_for_function("() => document.getElementById('lang-toggle').textContent === 'KO'")
    label = page.get_attribute("#lang-toggle", "aria-label") or ""
    assert label.startswith("KO, ")


def test_header_sys_info_name_contains_visible_text(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    config = {"embedding": {"provider": "onnx", "model": "e5"}, "storage": {"backend": "sqlite"}}
    page.route(
        "**/api/config",
        lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(config)),
    )
    page.goto(mm_web_url)
    page.wait_for_function("() => !!document.getElementById('header-sys-info').textContent")
    text = page.text_content("#header-sys-info") or ""
    label = page.get_attribute("#header-sys-info", "aria-label") or ""
    assert text and label.startswith(text)


def test_results_divider_reports_its_value(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    page.click('.tab-btn[data-tab="search"]')
    divider = page.locator("#results-divider")
    before = int(divider.get_attribute("aria-valuenow") or "0")
    assert int(divider.get_attribute("aria-valuemin") or "0") == 250
    assert int(divider.get_attribute("aria-valuemax") or "0") >= 250
    divider.focus()
    page.keyboard.press("ArrowRight")
    after = int(divider.get_attribute("aria-valuenow") or "0")
    assert after > before or after == int(divider.get_attribute("aria-valuemax") or "0")


def test_sources_filter_has_a_label(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    assert page.get_attribute("#sources-filter", "aria-label") == "Filter sources"


def test_config_inputs_are_named_by_their_row(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    config = {
        "embedding": {"provider": "none", "model": "", "batch_size": 64},
        "storage": {"backend": "sqlite"},
    }
    page.route(
        "**/api/config",
        lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(config)),
    )
    page.goto(mm_web_url)
    page.click('.tab-btn[data-tab="settings"]')
    page.wait_for_selector("#cfg-embedding-batch_size", state="attached", timeout=5_000)
    labelled_by = page.get_attribute("#cfg-embedding-batch_size", "aria-labelledby")
    assert labelled_by == "cfglbl-embedding-batch_size"
    assert (page.text_content(f"#{labelled_by}") or "").strip()


def test_config_guide_is_a_focusable_region(page, mm_web_url: str) -> None:
    _boot(page, mm_web_url)
    guide = page.locator("#config-guide")
    assert guide.get_attribute("role") == "region"
    assert guide.get_attribute("tabindex") == "0"
    assert guide.get_attribute("aria-label")
