"""Opening an early saved search keeps its namespace filter (#3951)."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Page, Route, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser


def test_saved_search_waits_for_the_initial_namespace_list(page: Page, mm_web_url: str) -> None:
    install_default_stubs(page)
    pending: list[Route] = []
    searches: list[dict[str, list[str]]] = []
    page.route("**/api/namespaces", lambda route: pending.append(route))

    def search(route: Route) -> None:
        searches.append(parse_qs(urlsplit(route.request.url).query))
        route.fulfill(json={"results": []})

    page.route("**/api/search?**", search)
    saved = [{"name": "Saved notes", "query": "notes", "namespace": "a,b"}]
    page.add_init_script(
        f"localStorage.setItem('m2m-saved-queries', {json.dumps(json.dumps(saved))})"
    )
    goto_after_i18n_init(page, mm_web_url, lang="en")
    assert pending
    page.locator(".saved-chip-name", has_text="Saved notes").click()

    assert not searches
    with page.expect_response("**/api/search?**"):
        while pending:
            pending.pop(0).fulfill(json={"namespaces": [{"namespace": "a,b", "chunk_count": 1}]})
    expect(page.locator("#ns-filter")).to_have_value("a,b")
    expect(page.locator("#search-input")).to_have_value("notes")
    assert len(searches) == 1
    assert searches[0]["namespace_exact"] == ["a,b"]
