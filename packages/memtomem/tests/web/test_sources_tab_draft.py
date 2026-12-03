"""Open Sources editors survive tab changes and file filtering (#3293, #3750)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, Route, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
SOURCE_PATH = f"{MEMORY_DIR}/draft.md"
CHUNK_ID = "a1b2c3d4-0000-4000-8000-00000000000a"
OTHER_PATH = f"{MEMORY_DIR}/other.md"
OTHER_CHUNK_ID = "a1b2c3d4-0000-4000-8000-00000000000b"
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
        "chunk_count": 2,
        "file_count": 2,
        "source_file_count": 2,
    }
    files = {SOURCE_PATH: CHUNK_ID, OTHER_PATH: OTHER_CHUNK_ID}
    sources = [{"path": path, "memory_dir": MEMORY_DIR, "chunk_count": 1} for path in files]
    chunks = {
        path: {
            "id": chunk_id,
            "content": "Indexed note",
            "source_file": path,
            "chunk_type": "markdown_section",
            "start_line": 1,
            "end_line": 3,
            "heading_hierarchy": [],
            "tags": [],
            "namespace": "default",
        }
        for path, chunk_id in files.items()
    }

    def list_chunks(route: Route) -> None:
        path = parse_qs(urlsplit(route.request.url).query)["source"][0]
        route.fulfill(json={"chunks": [chunks[path]], "total": 1})

    page.route("**/api/memory-dirs/status", lambda route: route.fulfill(json={"dirs": [directory]}))
    page.route(SOURCES_ROUTE, lambda route: route.fulfill(json={"sources": sources, "total": 2}))
    page.route("**/api/chunks?source=**", list_chunks)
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


@pytest.mark.parametrize("view", ["Chunks", "Document"])
def test_filtering_out_and_reselecting_a_source_keeps_its_draft(
    page: Page, mm_web_url: str, view: str
) -> None:
    _install_source_stubs(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")

    page.get_by_role("tab", name="Sources", exact=True).click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name=view, exact=True).click()
    browser.get_by_role("button", name="Edit", exact=True).press("Enter")
    editor = browser.locator(".chunk-card-edit-area textarea")
    expect(editor).to_have_value(SOURCE_TEXT)
    editor.fill(DRAFT_TEXT)

    filter_input = page.locator("#sources-filter")
    tree = page.locator("#sources-list")
    draft_row = tree.locator(f'.source-item[title="{SOURCE_PATH}"]')
    other_row = tree.locator(f'.source-item[title="{OTHER_PATH}"]')
    filter_input.fill("other.md")
    expect(other_row).to_be_visible()
    expect(draft_row).to_have_count(0)
    expect(browser.locator(".file-path")).to_have_text(SOURCE_PATH)
    expect(tree.locator(".source-item.active")).to_have_count(0)
    expect(editor).to_have_value(DRAFT_TEXT)

    filter_input.clear()
    expect(tree.locator(".source-item.active")).to_have_attribute("title", SOURCE_PATH)
    draft_row.press("Enter")
    expect(editor).to_have_value(DRAFT_TEXT)
    editor.press("End")
    editor.press_sequentially(" and continued editing")

    with page.expect_response(
        lambda response: (
            response.url.endswith(f"/api/chunks/{CHUNK_ID}") and response.request.method == "PATCH"
        )
    ) as saved:
        browser.get_by_role("button", name="Save", exact=True).press("Enter")
    assert saved.value.ok
    assert saved.value.request.post_data_json == {
        "new_content": f"{DRAFT_TEXT} and continued editing",
        "base_hash": BASE_HASH,
    }
