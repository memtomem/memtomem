"""Sources refreshes open cards after writes from Search (#3079, #3752)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, Request, Route, expect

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


def _install(page: Page, *, search_second: bool = False) -> list[str]:
    """Stub one file of two chunks. PATCH replaces A, and DELETE removes it.

    Returns the URLs of the browser's own listings (limit 100); the detail
    panel's prev/next buttons list the file at limit 500.
    """
    install_default_stubs(page)
    state: dict[str, dict[str, object] | None] = {"first": _chunk(A, "A indexed", 1)}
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
        first = state["first"]
        return [first, _chunk(B, "B indexed", 4)] if first else [_chunk(B, "B indexed", 4)]

    def listing(route, request: Request) -> None:
        if "limit=100" in request.url:
            listings.append(request.url)
        rows = chunks()
        route.fulfill(json={"chunks": rows, "total": len(rows)})

    def write_a(route, request: Request) -> None:
        if request.method == "PATCH":
            state["first"] = _chunk(A_SAVED, SAVED_TEXT, 1)
            route.fulfill(json={"id": A_SAVED})
        elif request.method == "DELETE":
            state["first"] = None
            route.fulfill(json={"deleted": 1})
        else:
            route.fallback()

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
    page.route(f"**/api/chunks/{A}", write_a)

    def search(route) -> None:
        chunk = _chunk(B, "B indexed", 4) if search_second else state["first"]
        results = [{"chunk": chunk, "score": 0.5, "rank": 1, "source": "bm25"}] if chunk else []
        route.fulfill(json={"results": results})

    page.route(
        "**/api/search?**",
        search,
    )
    return listings


def _save_a_from_search(page: Page) -> None:
    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_have_count(1)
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


def _bulk_delete_a_from_mobile_search(page: Page) -> None:
    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    page.locator("#mobile-back-btn").click()
    page.locator(f'.result-checkbox[data-id="{A}"]').check()
    page.locator("#bulk-delete-btn").click()
    page.locator("#confirm-ok-btn").click()
    page.wait_for_function("() => STATE.sourcesBrowserStale")


@pytest.mark.parametrize("with_draft", [False, True], ids=["view", "draft"])
def test_sources_delete_updates_search_detail_navigation(
    page: Page, mm_web_url: str, with_draft: bool
) -> None:
    _install(page, search_second=True)
    goto_after_i18n_init(page, mm_web_url, lang="en")
    search = page.get_by_role("tab", name="Search", exact=True)
    search.click()
    page.locator("#search-input").fill("note")
    selected = page.locator(f'.result-item.selected[data-id="{B}"]')
    expect(selected).to_be_visible()
    position = page.locator("#d-source-pos")
    prev = page.locator("#d-prev-btn")
    expect(position).to_have_text("2/2")
    expect(prev).to_be_enabled()
    editor = page.locator("#d-editor")
    if with_draft:
        page.locator("#d-view-btn").click()
        expect(editor).to_have_value("b source")
        editor.fill(B_DRAFT)

    page.get_by_role("tab", name="Sources", exact=True).click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name="Chunks", exact=True).click()
    card_a = browser.locator(f'.chunk-card[data-chunk-id="{A}"]')
    card_a.locator(".card-delete-btn").click()
    page.locator("#confirm-ok-btn").click()
    expect(card_a).to_have_count(0)

    search.click()
    expect(selected).to_be_visible()
    expect(position).to_have_text("1/1", timeout=3000)
    expect(prev).to_be_disabled()
    if with_draft:
        expect(editor).to_have_value(B_DRAFT)


def _save_a_from_sources(page: Page) -> None:
    page.get_by_role("tab", name="Sources", exact=True).click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name="Chunks", exact=True).click()
    card = browser.locator(f'.chunk-card[data-chunk-id="{A}"]')
    card.locator(".card-edit-btn").click()
    editor = card.locator(".chunk-card-edit-area textarea")
    expect(editor).to_have_value("a source")
    editor.fill(SAVED_TEXT)
    card.get_by_role("button", name="Save", exact=True).click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_contain_text(SAVED_TEXT)


@pytest.mark.parametrize("same_chunk", [False, True], ids=["sibling", "retired"])
def test_sources_save_clears_detail_lists_but_keeps_the_draft(
    page: Page, mm_web_url: str, same_chunk: bool
) -> None:
    _install(page, search_second=not same_chunk)
    selected = A if same_chunk else B
    neighbour = _chunk(B, "B indexed", 4) if same_chunk else _chunk(A, "A indexed", 1)
    page.route(
        f"**/api/chunks/{selected}/similar?**",
        lambda route: route.fulfill(json={"results": [{"chunk": neighbour, "score": 0.8}]}),
    )
    goto_after_i18n_init(page, mm_web_url, lang="en")
    search = page.get_by_role("tab", name="Search", exact=True)
    search.click()
    page.locator("#search-input").fill("note")
    page.locator("#d-view-btn").click()
    editor = page.locator("#d-editor")
    expect(editor).to_have_value(f"{selected[-1]} source")
    editor.fill("My unsaved draft")

    # These controls are hidden by default. Exercise their real click handlers.
    page.evaluate("() => { show(qs('d-source-btn')); show(qs('d-similar-btn')); }")
    source = page.locator("#d-source-btn")
    similar = page.locator("#d-similar-btn")
    source.click()
    expect(page.locator("#source-chunks-list")).to_contain_text("A indexed")
    similar.click()
    expect(page.locator("#similar-list .similar-card")).to_be_visible()

    _save_a_from_sources(page)
    search.click()
    expect(editor).to_have_value("My unsaved draft")
    expect(page.locator("#source-chunks-panel")).to_be_hidden()
    expect(page.locator("#similar-panel")).to_be_hidden()
    expect(page.locator("#similar-list, #source-chunks-list")).to_have_text(["", ""])
    if same_chunk:
        expect(similar).to_be_disabled()
    else:
        expect(similar).to_be_enabled()
    source.click()
    expect(page.locator("#source-chunks-list")).to_contain_text(SAVED_TEXT)
    expect(page.locator(f'#source-chunks-list [data-id="{A}"]')).to_have_count(0)


def test_a_sources_save_fences_a_pre_write_detail_listing(page: Page, mm_web_url: str) -> None:
    _install(page, search_second=True)
    old_listing: list[Route] = []
    nav_url = "**/api/chunks?source=**&limit=500"
    page.route(nav_url, lambda route: old_listing.append(route), times=1)
    goto_after_i18n_init(page, mm_web_url, lang="en")
    search = page.get_by_role("tab", name="Search", exact=True)
    search.click()
    with page.expect_request(nav_url):
        page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{B}"]')).to_be_visible()

    _save_a_from_sources(page)
    assert len(old_listing) == 1
    old_listing[0].fulfill(
        json={"chunks": [_chunk(A, "A indexed", 1), _chunk(B, "B indexed", 4)], "total": 2}
    )

    search.click()
    expect(page.locator("#d-source-pos")).to_have_text("2/2")
    page.locator("#d-prev-btn").click()
    expect(page.locator("#d-code-view")).to_contain_text(SAVED_TEXT)


@pytest.mark.parametrize("mobile", [False, True], ids=["desktop", "mobile"])
def test_a_detail_save_refreshes_the_open_card_list(
    page: Page, mm_web_url: str, mobile: bool
) -> None:
    if mobile:
        page.set_viewport_size({"width": 390, "height": 844})
    listings = _install(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")
    sources_tab = page.get_by_role("tab", name="Sources", exact=True)
    sources_tab.click()
    if mobile:
        page.locator(f'#sources-list .source-item[title="{SOURCE_PATH}"]').click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name="Chunks", exact=True).click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_be_visible()
    before = len(listings)

    _save_a_from_search(page)
    # The write itself refetches the list, before Sources is shown again.
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_have_count(1)
    assert len(listings) == before + 1

    with page.expect_response("**/api/sources?limit=10000"):
        sources_tab.click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_contain_text(SAVED_TEXT)
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_have_count(0)
    if mobile:
        # Returning to an already refreshed mobile pane should reuse its cards.
        assert len(listings) == before + 1


@pytest.mark.parametrize("with_draft", [False, True], ids=["idle", "draft"])
def test_returning_to_mobile_sources_refreshes_stale_cards(
    page: Page, mm_web_url: str, with_draft: bool
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    listings = _install(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")

    sources_tab = page.get_by_role("tab", name="Sources", exact=True)
    sources_tab.click()
    page.locator(f'#sources-list .source-item[title="{SOURCE_PATH}"]').click()
    browser = page.locator("#chunks-browser")
    card_a = browser.locator(f'.chunk-card[data-chunk-id="{A}"]')
    card_b = browser.locator(f'.chunk-card[data-chunk-id="{B}"]')
    expect(card_a).to_be_visible()
    before = len(listings)

    editor = card_b.locator(".chunk-card-edit-area textarea")
    if with_draft:
        card_b.get_by_role("button", name="Edit", exact=True).press("Enter")
        expect(editor).to_have_value("b source")
        editor.fill(B_DRAFT)

    _bulk_delete_a_from_mobile_search(page)
    assert len(listings) == before

    sources_tab.click()
    if with_draft:
        notice = browser.locator(".chunks-refresh-held")
        expect(notice).to_be_visible()
        expect(editor).to_have_value(B_DRAFT)
        expect(card_a).to_be_visible()
        assert len(listings) == before
        card_b.get_by_role("button", name="Cancel", exact=True).press("Enter")
        expect(notice).to_have_count(0)

    expect(card_a).to_have_count(0)
    expect(card_b).to_be_visible()
    assert len(listings) == before + 1


def test_failed_mobile_refresh_still_allows_returning_to_the_source_list(
    page: Page, mm_web_url: str
) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    _install(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")

    sources_tab = page.get_by_role("tab", name="Sources", exact=True)
    source = page.locator(f'#sources-list .source-item[title="{SOURCE_PATH}"]')
    browser = page.locator("#chunks-browser")
    sources_tab.click()
    source.click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_be_visible()
    _bulk_delete_a_from_mobile_search(page)

    page.route(
        "**/api/chunks?source=**",
        lambda route: route.fulfill(status=503, json={"detail": "Chunk list unavailable"}),
        times=1,
    )
    sources_tab.click()
    expect(browser.get_by_text("Chunk list unavailable")).to_be_visible()
    back = browser.get_by_role("button", name="Back to sources", exact=True)
    expect(back).to_be_visible()
    back.click()
    expect(source).to_be_visible()

    source.click()
    expect(browser.locator(f'.chunk-card[data-chunk-id="{B}"]')).to_be_visible()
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
        "This list reloads when all open edits are closed."
    )
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A}"] .card-edit-btn')).to_be_disabled()
    assert len(listings) == before

    card_b.get_by_role("button", name="Cancel", exact=True).press("Enter")
    expect(browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')).to_contain_text(SAVED_TEXT)
    expect(browser.locator(".chunks-refresh-held")).to_have_count(0)
    assert len(listings) == before + 1
