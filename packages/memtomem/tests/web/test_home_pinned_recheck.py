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


def _wait_checks_done(page: Page) -> None:
    page.wait_for_function("() => _pinCheckInFlight.size === 0 && _pinCheckPending.size === 0")


def _assert_every_pin_read_after_the_save(page: Page, store: _Store) -> None:
    # Every pin is read after the write, whatever path it stored: the sibling
    # B under its pre-migration path, and C in another file.
    assert sorted(set(store.reads_after_patch)) == sorted([A, B, C])
    pins = _pins(page)
    assert pins[A]["stale"] is True
    assert pins[B]["stale"] is True
    # A 200 replaces the stored preview with what the read returned.
    assert pins[C] == {"source": OTHER_PATH, "snippet": "c body", "stale": False}


class _Store:
    """Stubbed chunk reads: an id in ``retired`` answers 404."""

    def __init__(self, page: Page) -> None:
        self.retired: set[str] = set()
        self.reads: list[str] = []
        # Reads answered after the PATCH, in order.
        self.reads_after_patch: list[str] = []
        self.patched = False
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
                self.patched = True
                route.fulfill(json=_chunk(A_SAVED, "A saved"))
                return
            self.reads.append(chunk_id)
            if self.patched:
                self.reads_after_patch.append(chunk_id)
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
    _wait_checks_done(page)
    _assert_every_pin_read_after_the_save(page, store)

    page.get_by_role("tab", name="Home", exact=True).click()
    expect(page.locator(".home-pinned-stale")).to_have_count(2)


def test_a_sources_card_save_marks_retired_pins(page: Page, mm_web_url: str) -> None:
    _seed_pins(page, _three_pins())
    store = _Store(page)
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
    _wait_checks_done(page)
    _assert_every_pin_read_after_the_save(page, store)


def test_a_save_reads_again_a_pin_whose_read_was_in_flight(page: Page, mm_web_url: str) -> None:
    # B's Home-load read starts before the save and answers 200 after it; the
    # save must not rest on that answer, and B is read again.
    _seed_pins(page, {B: {"source": SOURCE_PATH, "snippet": "B pinned"}})
    store = _Store(page)
    held: list[Route] = []
    answer_b = store._handler(B, SOURCE_PATH)

    def hold_first(route: Route, request: Request) -> None:
        if not held:
            held.append(route)
            return
        answer_b(route, request)

    page.route(f"**/api/chunks/{B}", hold_first)
    with page.expect_request(f"**/api/chunks/{B}"):
        goto_after_i18n_init(page, f"{mm_web_url}/#home", lang="en")
    assert held, "Home load should have read the pin"

    _save_a_from_detail(page)
    # The PATCH response can arrive before the save handler runs; the saved
    # result leaving the list comes after that handler asked for the checks.
    expect(page.locator(f'.result-item[data-id="{A}"]')).to_have_count(0)
    held[0].fulfill(json=_chunk(B, "B before the save"))

    _wait_stale(page, B, True)
    _wait_checks_done(page)
    assert store.reads_after_patch == [B]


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
    seeded = {
        A: {"source": SOURCE_PATH, "snippet": "A pinned", "stale": True},
        C: {"source": OTHER_PATH, "snippet": "C pinned"},
    }
    _seed_pins(page, seeded)
    install_default_stubs(page)
    answered: list[str] = []

    def fail(chunk_id: str):
        def handle(route: Route) -> None:
            answered.append(chunk_id)
            route.fulfill(status=500, json={})

        return handle

    page.route(f"**/api/chunks/{A}", fail(A))
    page.route(f"**/api/chunks/{C}", fail(C))

    goto_after_i18n_init(page, f"{mm_web_url}/#home", lang="en")
    page.wait_for_function("(n) => _pinReadSeq >= n", arg=2)
    _wait_checks_done(page)
    assert sorted(answered) == sorted([A, C])
    assert _pins(page) == seeded
    expect(page.locator("#home-pinned-list .home-pinned-stale-badge")).to_have_count(1)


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
    # The seed has no ``stale`` key; wait for the click's own answer to land.
    page.wait_for_function(
        "(id) => { const p = JSON.parse(localStorage.getItem('m2m-pins'))[id];"
        " return p.stale === false && p.snippet === 'A body'; }",
        arg=A,
    )
    held[0].fulfill(status=404, json={"detail": "Chunk not found"})
    # The held read has answered once no check is in flight.
    page.wait_for_function("() => _pinCheckInFlight.size === 0")
    assert _pins(page)[A].get("stale") is False
    expect(page.locator("#home-pinned-list .home-pinned-stale")).to_have_count(0)


def test_re_pinning_during_a_read_reads_the_new_pin(page: Page, mm_web_url: str) -> None:
    # The Home-load read of A is still out when A is unpinned and pinned again
    # from a result that predates its retirement. That read started before
    # the new pin and is ignored, so the new pin needs a read of its own.
    _seed_pins(page, {A: {"source": SOURCE_PATH, "snippet": "A pinned"}})
    store = _Store(page)
    held: list[Route] = []
    answer_a = store._handler(A, SOURCE_PATH)

    def hold_first(route: Route, request: Request) -> None:
        if request.method == "GET" and not held:
            held.append(route)
            return
        answer_a(route, request)

    page.route(f"**/api/chunks/{A}", hold_first)
    with page.expect_request(f"**/api/chunks/{A}"):
        goto_after_i18n_init(page, f"{mm_web_url}/#home", lang="en")
    assert held, "Home load should have read the pin"

    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_be_visible()
    pin_btn = page.locator("#d-pin-btn")
    expect(pin_btn).to_have_text("★ Pinned")
    pin_btn.click()
    expect(pin_btn).to_have_text("☆ Pin")
    store.retired = {A}
    pin_btn.click()
    expect(pin_btn).to_have_text("★ Pinned")
    held[0].fulfill(json=_chunk(A, "A before it was retired"))

    _wait_stale(page, A, True)


def test_a_home_visit_during_a_read_reads_the_pin_again(page: Page, mm_web_url: str) -> None:
    # The read a new pin starts is still out when the chunk is removed and
    # Home is opened. Its 200 predates the removal, so Home's visit must get
    # a read of its own after it.
    store = _Store(page)
    held: list[Route] = []
    answer_a = store._handler(A, SOURCE_PATH)

    def hold_first(route: Route, request: Request) -> None:
        if request.method == "GET" and not held:
            held.append(route)
            return
        answer_a(route, request)

    page.route(f"**/api/chunks/{A}", hold_first)
    goto_after_i18n_init(page, mm_web_url, lang="en")
    page.get_by_role("tab", name="Search", exact=True).click()
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_be_visible()
    with page.expect_request(f"**/api/chunks/{A}"):
        page.locator("#d-pin-btn").click()
    assert held, "creating the pin should have read it"

    store.retired = {A}
    page.get_by_role("tab", name="Home", exact=True).click()
    expect(page.locator(f'#home-pinned-list .home-pinned-open[data-id="{A}"]')).to_be_visible()
    held[0].fulfill(json=_chunk(A, "A before it was removed"))

    _wait_stale(page, A, True)


def test_a_click_does_not_open_a_pin_a_later_read_found_gone(page: Page, mm_web_url: str) -> None:
    # A click's 200 is still out when a later check (as after a save) finds the
    # chunk gone. The click must follow the later answer, not navigate.
    _seed_pins(page, {A: {"source": SOURCE_PATH, "snippet": "A pinned"}})
    store = _Store(page)
    held: list[Route] = []
    armed = {"click": False}
    answer_a = store._handler(A, SOURCE_PATH)

    def hold_the_click(route: Route, request: Request) -> None:
        if armed["click"] and not held:
            held.append(route)
            return
        answer_a(route, request)

    page.route(f"**/api/chunks/{A}", hold_the_click)
    goto_after_i18n_init(page, f"{mm_web_url}/#home", lang="en")
    page.wait_for_function("() => _pinReadSeq > 0")
    _wait_checks_done(page)
    opener = page.locator(f'#home-pinned-list .home-pinned-open[data-id="{A}"]')
    armed["click"] = True
    with page.expect_request(f"**/api/chunks/{A}"):
        opener.click()
    assert held, "the click should have read the pin"

    store.retired = {A}
    page.evaluate("(id) => checkPins([id])", A)
    _wait_stale(page, A, True)
    held[0].fulfill(json=_chunk(A, "A before it was removed"))

    expect(page.locator("#toast-container .toast-error")).to_contain_text(
        "Pinned chunk no longer exists"
    )
    assert not page.locator("#tabbtn-sources.active").count()
    assert _pins(page)[A]["stale"] is True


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


def test_a_preview_read_while_storage_was_full_survives_the_next_write(
    page: Page, mm_web_url: str
) -> None:
    # A 200 arrives while the pins key cannot be written, so its preview is
    # kept in memory. Once storage works again, the next read's 404 is stored
    # together with that preview rather than over the older stored one.
    _seed_pins(page, {A: {"source": OLD_SOURCE_PATH, "snippet": "A pinned"}})
    page.add_init_script(
        """
        window.__pinsFull = true;
        const original = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
          if (key === 'm2m-pins' && window.__pinsFull && this.getItem('m2m-pins') !== null) {
            throw new DOMException('quota', 'QuotaExceededError');
          }
          return original.call(this, key, value);
        };
        """
    )
    store = _Store(page)
    goto_after_i18n_init(page, f"{mm_web_url}/#home", lang="en")
    expect(page.locator("#home-pinned-list .home-pinned-snippet")).to_have_text("a body")
    assert _pins(page)[A] == {"source": OLD_SOURCE_PATH, "snippet": "A pinned"}

    page.evaluate("() => { window.__pinsFull = false; }")
    store.retired = {A}
    page.evaluate("(id) => checkPins([id])", A)
    _wait_stale(page, A, True)
    assert _pins(page)[A] == {"source": SOURCE_PATH, "snippet": "a body", "stale": True}
