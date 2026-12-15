"""Distinguish a refused stats request from a genuinely empty index (#4049)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

REFUSAL = "An indexing.project_memory_dirs entry is a symbolic link loop"


def test_home_statistics_show_unavailable_and_recover_to_empty(page: Page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.route("**/api/stats", lambda route: route.fulfill(status=409, json={"detail": REFUSAL}))
    page.route(
        "**/api/config", lambda route: route.fulfill(json={"storage": {"backend": "sqlite"}})
    )
    goto_after_i18n_init(page, f"{mm_web_url}/#home", lang="en")

    recent = page.locator("#home-recent-list")
    file_types = page.locator("#home-type-chart")
    sizes = page.locator("#home-chunk-dist")
    health = page.locator("#home-health-info")
    last_indexed = health.locator(".home-health-item").filter(has_text="Last Indexed")
    expect(recent).to_contain_text(REFUSAL)
    expect(file_types).to_have_text("Index statistics unavailable")
    expect(sizes).to_have_text("Index statistics unavailable")
    expect(last_indexed.locator(".home-health-value")).to_have_text("—")
    expect(health).to_contain_text("sqlite")

    page.unroute("**/api/stats")
    page.route("**/api/stats", lambda route: route.fulfill(json={"home_sources": []}))
    page.evaluate("() => loadDashboard()")
    expect(file_types).to_have_text("No files indexed")
    expect(sizes).to_have_text("No data")
    expect(last_indexed.locator(".home-health-value")).to_have_text("Never")
    expect(recent).not_to_contain_text(REFUSAL)


@pytest.mark.parametrize(("status", "expected"), [(200, "0"), (409, "—"), (500, "?")])
def test_reset_count_reports_unavailable_on_scope_refusal(
    page: Page, mm_web_url: str, status: int, expected: str
) -> None:
    install_default_stubs(page)
    payload = {"stored_chunks": 0} if status == 200 else {"detail": REFUSAL}
    page.route(
        "**/api/stats?totals_only=true", lambda route: route.fulfill(status=status, json=payload)
    )
    goto_after_i18n_init(page, mm_web_url, lang="en")
    page.evaluate("() => loadResetInfo()")
    expect(page.locator("#reset-chunk-count")).to_have_text(expected)
