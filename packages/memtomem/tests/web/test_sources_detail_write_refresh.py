"""A detail-panel save refreshes the Sources card list on its file (#3079)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Request, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
SOURCE_PATH = f"{MEMORY_DIR}/note.md"
A = "a1b2c3d4-0000-4000-8000-00000000000a"
A_SAVED = "a1b2c3d4-0000-4000-8000-0000000000a2"
B = "a1b2c3d4-0000-4000-8000-00000000000b"
SAVED_TEXT = "A as saved from search"
B_DRAFT = "B draft kept in Sources"


def _chunk(chunk_id: str, content: str, start: int) -> dict[str, object]:
    return {
        "id": chunk_id,
        "content": content,
        "source_file": SOURCE_PATH,
        "chunk_type": "markdown_section",
        "start_line": start,
        "end_line": start + 2,
        "heading_hierarchy": [],
        "tags": [],
        "namespace": "default",
    }


def _install(page: Page) -> list[str]:
    """Stub one file of two chunks; a PATCH of A replaces it with A_SAVED.

    Returns the URLs of the browser's own listings (limit 100); the detail
    panel's prev/next buttons list the file at limit 500.
    """
    install_default_stubs(page)
    state = {"saved": False}
    listings: list[str] = []
    directory = {
        "path": MEMORY_DIR,
        "provider": "user",
        "category": "user",
        "exists": True,
        "chunk_count": 2,
        "file_count": 1,
        "source_file_count": 1,
    }
    source = {"path": SOURCE_PATH, "memory_dir": MEMORY_DIR, "chunk_count": 2}

    def chunks() -> list[dict[str, object]]:
        first = _chunk(A_SAVED, SAVED_TEXT, 1) if state["saved"] else _chunk(A, "A indexed", 1)
        return [first, _chunk(B, "B indexed", 4)]

    def listing(route, request: Request) -> None:
        if "limit=100" in request.url:
            listings.append(request.url)
        route.fulfill(json={"chunks": chunks(), "total": 2})

    def patch(route, request: Request) -> None:
        if request.method != "PATCH":
            route.fallback()
            return
        state["saved"] = True
        route.fulfill(json={"id": A_SAVED})

    page.route("**/api/memory-dirs/status", lambda route: route.fulfill(json={"dirs": [directory]}))
    page.route(
        "**/api/sources?limit=10000",
        lambda route: route.fulfill(json={"sources": [source], "total": 1}),
    )
    page.route("**/api/chunks?source=**", listing)

    def source_text(letter: str):
        return lambda route: route.fulfill(
            json={"text": f"{letter} source", "base_hash": letter * 64}
        )

    for chunk_id in (A, B):
        page.route(f"**/api/chunks/{chunk_id}/source", source_text(chunk_id[-1]))
    page.route(f"**/api/chunks/{A}", patch)
    page.route(
        "**/api/search?**",
        lambda route: route.fulfill(
            json={
                "results": [
                    {"chunk": _chunk(A, "A indexed", 1), "score": 0.5, "rank": 1, "source": "bm25"}
                ]
            }
        ),
    )
    return listings


def _save_a_from_search(page: Page) -> None:
    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_be_visible()
    page.locator("#d-view-btn").click()
    editor = page.locator("#d-editor")
    expect(editor).to_have_value("a source")
    editor.fill(SAVED_TEXT)
    with page.expect_response(
        lambda response: (
            response.url.endswith(f"/api/chunks/{A}") and response.request.method == "PATCH"
        )
    ):
        page.locator("#d-save-btn").click()


def test_a_detail_save_refreshes_the_open_card_list(page: Page, mm_web_url: str) -> None:
    listings = _install(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")
    sources_tab = page.get_by_role("tab", name="Sources", exact=True)
    sources_tab.click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name="Chunks", exact=True).click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_be_visible()
    before = len(listings)

    _save_a_from_search(page)
    # The write itself refetches the list, before Sources is shown again.
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_have_count(1)
    assert len(listings) == before + 1

    sources_tab.click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_contain_text(SAVED_TEXT)
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_have_count(0)


def test_a_detail_save_waits_for_an_open_card_editor(page: Page, mm_web_url: str) -> None:
    listings = _install(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")
    sources_tab = page.get_by_role("tab", name="Sources", exact=True)
    sources_tab.click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name="Chunks", exact=True).click()
    card_b = browser.locator(f'.chunk-card[data-chunk-id="{B}"]')
    card_b.get_by_role("button", name="Edit", exact=True).press("Enter")
    editor = card_b.locator(".chunk-card-edit-area textarea")
    expect(editor).to_have_value("b source")
    editor.fill(B_DRAFT)
    before = len(listings)

    _save_a_from_search(page)
    sources_tab.click()
    expect(editor).to_be_visible()
    expect(editor).to_have_value(B_DRAFT)
    expect(browser.locator(".chunks-refresh-held")).to_have_text(
        "This file changed. The list reloads when all open edits are closed."
    )
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"] .card-edit-btn')).to_be_disabled()
    assert len(listings) == before

    card_b.get_by_role("button", name="Cancel", exact=True).press("Enter")
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_contain_text(SAVED_TEXT)
    expect(browser.locator(".chunks-refresh-held")).to_have_count(0)
    assert len(listings) == before + 1
