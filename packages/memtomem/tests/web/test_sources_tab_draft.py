"""Open Sources editors survive leaving and returning to the tab (#3293)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
SOURCE_PATH = f"{MEMORY_DIR}/draft.md"
CHUNK_ID = "a1b2c3d4-0000-4000-8000-00000000000a"
SOURCE_TEXT = "Original note text"
DRAFT_TEXT = "Draft kept across tabs"
BASE_HASH = "a" * 64
SOURCES_ROUTE = "**/api/sources?limit=10000"
CHUNK_ROUTE = f"**/api/chunks/{CHUNK_ID}"


def _install_source_stubs(page: Page) -> None:
    install_default_stubs(page)
    directory = {
        "path": MEMORY_DIR,
        "provider": "user",
        "category": "user",
        "exists": True,
        "chunk_count": 1,
        "file_count": 1,
        "source_file_count": 1,
    }
    source = {"path": SOURCE_PATH, "memory_dir": MEMORY_DIR, "chunk_count": 1}
    chunk = {
        "id": CHUNK_ID,
        "content": "Indexed note",
        "source_file": SOURCE_PATH,
        "chunk_type": "markdown_section",
        "start_line": 1,
        "end_line": 3,
        "heading_hierarchy": [],
        "tags": [],
        "namespace": "default",
    }
    page.route("**/api/memory-dirs/status", lambda route: route.fulfill(json={"dirs": [directory]}))
    page.route(SOURCES_ROUTE, lambda route: route.fulfill(json={"sources": [source], "total": 1}))
    page.route(
        "**/api/chunks?source=**", lambda route: route.fulfill(json={"chunks": [chunk], "total": 1})
    )
    page.route(
        f"{CHUNK_ROUTE}/source",
        lambda route: route.fulfill(json={"text": SOURCE_TEXT, "base_hash": BASE_HASH}),
    )
    page.route(CHUNK_ROUTE, lambda route: route.fulfill(json={"id": CHUNK_ID}))


@pytest.mark.parametrize("view", ["Chunks", "Document"])
def test_returning_to_sources_keeps_the_open_draft(page: Page, mm_web_url: str, view: str) -> None:
    _install_source_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")

    sources_tab = page.get_by_role("tab", name="Sources", exact=True)
    sources_tab.click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name=view, exact=True).click()
    browser.get_by_role("button", name="Edit", exact=True).press("Enter")
    editor = browser.locator(".chunk-card-edit-area textarea")
    expect(editor).to_have_value(SOURCE_TEXT)
    editor.fill(DRAFT_TEXT)

    page.get_by_role("tab", name="Home", exact=True).click()
    with page.expect_response(SOURCES_ROUTE):
        sources_tab.click()
    expect(page.locator("#sources-list .source-item.active")).to_have_attribute(
        "title", SOURCE_PATH
    )
    expect(editor).to_be_visible()
    expect(editor).to_have_value(DRAFT_TEXT)

    with page.expect_response(
        lambda response: (
            response.url.endswith(f"/api/chunks/{CHUNK_ID}") and response.request.method == "PATCH"
        )
    ) as saved:
        browser.get_by_role("button", name="Save", exact=True).press("Enter")
    assert saved.value.ok
    assert saved.value.request.post_data_json == {"new_content": DRAFT_TEXT, "base_hash": BASE_HASH}
