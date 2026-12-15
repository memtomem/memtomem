"""Browser coverage for the Korean Search empty and failure states.

These rendered as English literals under ``ko`` until they moved to
``search.no_results`` / ``search.no_results_hint`` / ``search.failed``.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


def _run_search(page, query: str) -> None:
    page.locator('[data-tab="search"]').click()
    page.locator("#search-input").fill(query)
    with page.expect_response(lambda r: "/api/search?" in r.url, timeout=5_000):
        page.locator("#search-input").press("Enter")


def test_no_results_state_is_translated(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.route(
        "**/api/search?**",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"results": [], "total": 0, "retrieval_stats": {}}),
        ),
    )
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.no_results")
    _run_search(page, "zebrafish")

    empty = page.locator("#results-empty")
    expect(empty).to_contain_text("검색 결과가 없습니다")
    expect(empty).to_contain_text("다른 키워드나 필터로 시도해 보세요")
    expect(empty).not_to_contain_text("No results found")


def test_search_failure_state_is_translated(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.route(
        "**/api/search?**",
        lambda r: r.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"detail": "boom"}),
        ),
    )
    goto_after_i18n_init(page, mm_web_url, lang="ko", probe_key="search.failed")
    _run_search(page, "zebrafish")

    expect(page.locator("#results-list")).to_contain_text("검색에 실패했습니다")
