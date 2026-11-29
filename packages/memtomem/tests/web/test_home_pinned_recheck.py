"""Pins are read again after an edit, on Home load and when created (#3079 item 2).

An edit re-indexes its whole file, so the edited chunk's id and a sibling's
can be retired. A pin's ``stale`` flag follows what a by-id read of it
answers, so these tests drive the reads and check the flag and the Home row.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import Page, Request, Route, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
SOURCE_PATH = f"{MEMORY_DIR}/note.md"
# Where the sibling's pin says it lives: the file was migrated after it was
# pinned, so its stored path no longer names the file a save reports.
OLD_SOURCE_PATH = "/old/note.md"
OTHER_PATH = f"{MEMORY_DIR}/other.md"
A = "a1b2c3d4-0000-4000-8000-00000000000a"
A_SAVED = "a1b2c3d4-0000-4000-8000-0000000000a2"
B = "a1b2c3d4-0000-4000-8000-00000000000b"
C = "a1b2c3d4-0000-4000-8000-00000000000c"


def _chunk(chunk_id: str, content: str, source: str = SOURCE_PATH) -> dict[str, object]:
    return {
        "id": chunk_id,
        "content": content,
        "source_file": source,
        "chunk_type": "markdown_section",
        "start_line": 1,
        "end_line": 3,
        "heading_hierarchy": [],
        "tags": [],
        "namespace": "default",
    }


def _seed_pins(page: Page, pins: dict[str, dict[str, object]]) -> None:
    page.add_init_script(f"localStorage.setItem('m2m-pins', {json.dumps(json.dumps(pins))});")


def _pins(page: Page) -> dict[str, dict[str, object]]:
    return page.evaluate("() => JSON.parse(localStorage.getItem('m2m-pins') || '{}')")


def _wait_stale(page: Page, chunk_id: str, value: bool) -> None:
    page.wait_for_function(
        "([id, v]) => Boolean((JSON.parse(localStorage.getItem('m2m-pins') || '{}')[id] || {})"
        ".stale) === v",
        arg=[chunk_id, value],
    )


class _Store:
    """Stubbed chunk reads: an id in ``retired`` answers 404."""

    def __init__(self, page: Page) -> None:
        self.retired: set[str] = set()
        self.reads: list[str] = []
        install_default_stubs(page)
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
        page.route(
            "**/api/memory-dirs/status", lambda route: route.fulfill(json={"dirs": [directory]})
        )
        page.route(
            "**/api/sources?limit=10000",
            lambda route: route.fulfill(json={"sources": [source], "total": 1}),
        )
        page.route(
            "**/api/chunks?source=**",
            lambda route: route.fulfill(
                json={"chunks": [_chunk(A, "A indexed"), _chunk(B, "B indexed")], "total": 2}
            ),
        )
        page.route(
            f"**/api/chunks/{A}/source",
            lambda route: route.fulfill(json={"text": "a source", "base_hash": "a" * 64}),
        )
        page.route(
            "**/api/search?**",
            lambda route: route.fulfill(
                json={
                    "results": [
                        {"chunk": _chunk(A, "A indexed"), "score": 0.5, "rank": 1, "source": "bm25"}
                    ]
                }
            ),
        )
        for chunk_id, source_path in ((A, SOURCE_PATH), (B, SOURCE_PATH), (C, OTHER_PATH)):
            page.route(f"**/api/chunks/{chunk_id}", self._handler(chunk_id, source_path))

    def _handler(self, chunk_id: str, source_path: str):
        def handle(route: Route, request: Request) -> None:
            if request.method == "PATCH":
                # The re-index retired the edited chunk and its sibling.
                self.retired |= {A, B}
                route.fulfill(json=_chunk(A_SAVED, "A saved"))
                return
            self.reads.append(chunk_id)
            if chunk_id in self.retired:
                route.fulfill(status=404, json={"detail": "Chunk not found"})
                return
            route.fulfill(json=_chunk(chunk_id, f"{chunk_id[-1]} body", source_path))

        return handle


def _save_a_from_detail(page: Page) -> None:
    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_be_visible()
    page.locator("#d-view-btn").click()
    editor = page.locator("#d-editor")
    expect(editor).to_have_value("a source")
    editor.fill("A saved")
    with page.expect_response(
        lambda r: r.url.endswith(f"/api/chunks/{A}") and r.request.method == "PATCH"
    ):
        page.locator("#d-save-btn").click()


def _three_pins() -> dict[str, dict[str, object]]:
    return {
        A: {"source": SOURCE_PATH, "snippet": "A pinned"},
        B: {"source": OLD_SOURCE_PATH, "snippet": "B pinned"},
        C: {"source": OTHER_PATH, "snippet": "C pinned"},
    }


def test_a_detail_save_marks_retired_pins_including_a_migrated_sibling(
    page: Page, mm_web_url: str
) -> None:
    _seed_pins(page, _three_pins())
    store = _Store(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")

    _save_a_from_detail(page)

    _wait_stale(page, A, True)
    _wait_stale(page, B, True)
    _wait_stale(page, C, False)
    pins = _pins(page)
    # A pin whose read answered 200 takes the read's path and text.
    assert pins[C]["source"] == OTHER_PATH
    # Read after the write, whatever path the sibling's pin stored.
    assert store.reads.count(B) >= 1

    page.get_by_role("tab", name="Home", exact=True).click()
    expect(page.locator(".home-pinned-stale")).to_have_count(2)


def test_a_sources_card_save_marks_retired_pins(page: Page, mm_web_url: str) -> None:
    _seed_pins(page, _three_pins())
    _Store(page)
    goto_after_i18n_init(page, mm_web_url, lang="en")

    page.get_by_role("tab", name="Sources", exact=True).click()
    browser = page.locator("#chunks-browser")
    browser.get_by_role("button", name="Chunks", exact=True).click()
    card = browser.locator(f'.chunk-card[data-chunk-id="{A}"]')
    card.get_by_role("button", name="Edit", exact=True).press("Enter")
    editor = card.locator(".chunk-card-edit-area textarea")
    expect(editor).to_have_value("a source")
    editor.fill("A saved")
    with page.expect_response(
        lambda r: r.url.endswith(f"/api/chunks/{A}") and r.request.method == "PATCH"
    ):
        card.get_by_role("button", name="Save", exact=True).press("Enter")

    _wait_stale(page, A, True)
    _wait_stale(page, B, True)
    _wait_stale(page, C, False)


def test_home_load_marks_and_clears_without_a_click(page: Page, mm_web_url: str) -> None:
    _seed_pins(
        page,
        {
            A: {"source": SOURCE_PATH, "snippet": "A pinned"},
            C: {"source": OTHER_PATH, "snippet": "C pinned", "stale": True},
        },
    )
    store = _Store(page)
    store.retired = {A}
    page.goto(f"{mm_web_url}/#home")

    _wait_stale(page, A, True)
    # Readable again: the badge clears.
    _wait_stale(page, C, False)
    rows = page.locator("#home-pinned-list .home-pinned-item")
    expect(rows).to_have_count(2)
    expect(page.locator("#home-pinned-list .home-pinned-stale-badge")).to_have_count(1)
    expect(
        page.locator(f'#home-pinned-list .home-pinned-open[data-id="{A}"] .home-pinned-stale-badge')
    ).to_have_count(1)


def test_a_failed_read_changes_nothing(page: Page, mm_web_url: str) -> None:
    _seed_pins(page, {A: {"source": SOURCE_PATH, "snippet": "A pinned", "stale": True}})
    install_default_stubs(page)
    page.route(f"**/api/chunks/{A}", lambda route: route.fulfill(status=500, json={}))

    with page.expect_response(f"**/api/chunks/{A}"):
        page.goto(f"{mm_web_url}/#home")
    expect(page.locator("#home-pinned-list .home-pinned-stale-badge")).to_have_count(1)
    assert _pins(page)[A] == {"source": SOURCE_PATH, "snippet": "A pinned", "stale": True}


def test_a_delayed_404_does_not_override_a_newer_200(page: Page, mm_web_url: str) -> None:
    _seed_pins(page, {A: {"source": SOURCE_PATH, "snippet": "A pinned"}})
    install_default_stubs(page)
    held: list[Route] = []

    def handle(route: Route) -> None:
        if not held:
            held.append(route)  # Home load's read: answered later, with 404
            return
        route.fulfill(json=_chunk(A, "A body"))

    page.route(f"**/api/chunks/{A}", handle)
    with page.expect_request(f"**/api/chunks/{A}"):
        page.goto(f"{mm_web_url}/#home")
    opener = page.locator(f'#home-pinned-list .home-pinned-open[data-id="{A}"]')
    opener.wait_for()
    assert held, "Home load should have read the pin"

    with page.expect_response(f"**/api/chunks/{A}"):
        opener.click()
    _wait_stale(page, A, False)
    held[0].fulfill(status=404, json={"detail": "Chunk not found"})
    # The held read has answered once no check is in flight.
    page.wait_for_function("() => _pinCheckInFlight.size === 0")
    assert _pins(page)[A].get("stale") is False
    expect(page.locator("#home-pinned-list .home-pinned-stale")).to_have_count(0)


def test_a_new_pin_is_read_when_created(page: Page, mm_web_url: str) -> None:
    store = _Store(page)
    # The search result is older than the re-index that retired it.
    store.retired = {A}
    goto_after_i18n_init(page, mm_web_url, lang="en")
    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_be_visible()
    page.locator("#d-pin-btn").click()

    _wait_stale(page, A, True)


def test_an_unstorable_result_still_shows_on_home(page: Page, mm_web_url: str) -> None:
    _seed_pins(page, {A: {"source": SOURCE_PATH, "snippet": "A pinned"}})
    # A full localStorage: writing the pins key throws after seeding.
    page.add_init_script(
        """
        const original = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
          if (key === 'm2m-pins' && this.getItem('m2m-pins') !== null) {
            throw new DOMException('quota', 'QuotaExceededError');
          }
          return original.call(this, key, value);
        };
        """
    )
    store = _Store(page)
    store.retired = {A}
    page.goto(f"{mm_web_url}/#home")

    expect(page.locator("#home-pinned-list .home-pinned-stale-badge")).to_have_count(1)
    assert "stale" not in _pins(page)[A]


def test_a_check_keeps_keyboard_focus_on_the_row(page: Page, mm_web_url: str) -> None:
    _seed_pins(page, {A: {"source": SOURCE_PATH, "snippet": "A pinned"}})
    install_default_stubs(page)
    held: list[Route] = []
    page.route(f"**/api/chunks/{A}", lambda route: held.append(route))

    with page.expect_request(f"**/api/chunks/{A}"):
        page.goto(f"{mm_web_url}/#home")
    remove = page.locator(f'#home-pinned-list .unpin-btn[data-id="{A}"]')
    remove.wait_for()
    # The dashboard re-renders the list when its own fetches finish; focus
    # after that, so only the pin check can touch the row.
    page.wait_for_function("() => !document.querySelector('#home-recent-list .loading-panel')")
    assert held, "Home load should have read the pin"
    remove.focus()
    held[0].fulfill(status=404, json={"detail": "Chunk not found"})

    expect(page.locator("#home-pinned-list .home-pinned-stale")).to_have_count(1)
    assert page.evaluate("() => document.activeElement?.classList.contains('unpin-btn') === true")
