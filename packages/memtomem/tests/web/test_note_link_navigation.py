"""Browser coverage for links in rendered notes (#3837)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Locator, Page, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

DESTINATION = "https://example.test/note#home"
NOTE = f"[Read elsewhere]({DESTINATION}) [**Local fragment**](#home) [Root URL](/#home)"


@pytest.fixture(params=["detail", "related"])
def rendered_note(request: pytest.FixtureRequest, page: Page, mm_web_url: str) -> Locator:
    install_default_stubs(page)
    results = [
        {
            "chunk": {
                "id": f"a1b2c3d4-0000-4000-8000-{i:012}",
                "source_file": f"/notes/links-{i}.md",
                "content": NOTE,
                "chunk_type": "markdown_section",
                "start_line": 1,
                "end_line": 1,
                "heading_hierarchy": [],
                "tags": [],
                "namespace": "default",
            },
            "score": 0.5,
            "rank": i,
            "source": "bm25",
        }
        for i in (1, 2)
    ]
    page.route("**/api/search?**", lambda route: route.fulfill(json={"results": results}))
    page.route("https://example.test/**", lambda route: route.fulfill(body="Destination"))
    goto_after_i18n_init(page, f"{mm_web_url}/#search")
    page.locator("#search-input").fill("note links")
    expect(page.locator(".result-item.selected")).to_have_count(1)

    if request.param == "related":
        page.locator("#related-toggle").click()
        expect(page.locator("#related-count")).to_have_text("1")
        page.locator("#related-list .similar-item").click()
        return page.locator("#related-preview [data-note-content]")
    return page.locator("#d-code-view")


def test_enter_follows_the_focused_note_link(page: Page, rendered_note: Locator) -> None:
    link = rendered_note.get_by_role("link", name="Read elsewhere")
    link.focus()
    expect(link).to_be_focused()
    page.keyboard.press("Enter")
    expect(page).to_have_url(DESTINATION, timeout=3000)


@pytest.mark.parametrize("text", ["Local fragment", "Root URL"])
def test_same_document_note_link_does_not_route_the_app(
    page: Page, rendered_note: Locator, text: str
) -> None:
    url = page.url
    history_length = page.evaluate("history.length")
    rendered_note.get_by_text(text, exact=True).click()
    assert page.url == url
    assert page.evaluate("history.length") == history_length
    expect(page.locator('.tab-btn[data-tab="search"]')).to_have_attribute("aria-selected", "true")
