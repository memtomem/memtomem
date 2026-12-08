"""Both chunk Save buttons, driven through the browser (#2329).

``tests-js/chunk-edit-shared-confirm.test.mjs`` pins ``saveChunkBody()`` by
calling it directly. These specs pin what sits between each button and that
helper: the listener, the busy state, when history is pushed, which toast each
outcome shows, the Sources refresh after a write, and the restore after a
decline or a refusal.

Two entry points:

* ``detail`` — the search detail panel's ``#d-save-btn``.
* ``card`` — the Save button ``_startChunkEdit`` builds in a Sources card.

Four outcomes, scripted on ``PATCH /api/chunks/{id}`` in the order the server
answers them (``routes/chunks.py``: the Gate B envelope comes before Gate A):

* ``user`` — one PATCH that writes.
* ``shared_confirmed`` — envelope, the user confirms, a PATCH that writes.
* ``shared_declined`` — envelope, the user cancels.
* ``shared_redaction`` — envelope, the user confirms, Gate A refuses on the
  shared tier, where no ``force_unsafe`` bypass may be offered (ADR-0011 §5).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, Route, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
SOURCE_PATH = f"{MEMORY_DIR}/note.md"
A = "a1b2c3d4-0000-4000-8000-00000000000a"
A_SAVED = "a1b2c3d4-0000-4000-8000-0000000000a2"
B = "a1b2c3d4-0000-4000-8000-00000000000b"
A_INDEXED = "A indexed"
A_SOURCE = "a source"
BASE_HASH = "a" * 64
DRAFT = "A as edited"
DRAFT_AGAIN = "A edited after the refusal"
HITS = 2

ENVELOPE = {
    "status": "needs_confirmation",
    "confirm": "confirm_project_shared",
    "reason": "This chunk lives in the project_shared tier.",
}
SHARED_REDACTION = {
    "detail": {
        "detail": "redaction_blocked",
        "hits": HITS,
        "surface": "web_api_chunk_edit",
        "scope": "project_shared",
    }
}

# Locale-pinned EN strings (``goto_after_i18n_init(lang="en")``). Each is also
# compared against ``t()`` in the page, so a locale edit fails loudly here
# rather than silently changing what the specs read.
SHARED_TITLE = "Save to Shared Memory"
SUCCESS = {"detail": "Chunk saved.", "card": "Chunk updated."}
FAILED_PREFIX = {"detail": "Save failed: ", "card": "Update failed: "}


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


# Records every PATCH at the moment the page starts it, before Playwright routes
# it, so a request that has started but not yet reached a route callback is
# still counted.
_FETCH_TRACE = """
(() => {
  window.__patches = [];
  const original = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : input.url;
    const method = ((init && init.method) || 'GET').toUpperCase();
    if (method === 'PATCH' && url.includes('/api/chunks/')) {
      let body = null;
      try { body = JSON.parse(init.body); } catch (_e) { body = init && init.body; }
      window.__patches.push({ method, url, body });
    }
    return original.apply(this, arguments);
  };
})();
"""

# Installed after boot, before Save. The modal counter counts only real
# hidden → shown transitions; the title is asserted on the visible dialog.
# A record's ``oldValue`` is the state before it; the state after it is the
# next record's ``oldValue``, or the live attribute for the last one. So an
# open and close delivered in one callback still count, and a redundant
# ``hidden = true`` does not.
_OBSERVERS = """
() => {
  window.__modalOpens = 0;
  window.__toasts = [];
  const modal = document.getElementById('confirm-modal');
  new MutationObserver(records => {
    records.forEach((r, i) => {
      const after = i + 1 < records.length
        ? records[i + 1].oldValue
        : r.target.getAttribute('hidden');
      if (r.oldValue !== null && after === null) {
        window.__modalOpens += 1;
      }
    });
  }).observe(modal, { attributes: true, attributeFilter: ['hidden'], attributeOldValue: true });
  new MutationObserver(records => {
    for (const r of records) {
      for (const n of r.addedNodes) {
        if (!(n instanceof Element) || !n.classList.contains('toast')) continue;
        const type = [...n.classList].find(c => c.startsWith('toast-')) || '';
        const msg = n.querySelector('.toast-msg');
        window.__toasts.push({ type, text: msg ? msg.textContent : '' });
      }
    }
  }).observe(document.getElementById('toast-container'), { childList: true });
}
"""


@dataclass
class Harness:
    """One file of two chunks; PATCH on A answers from ``script``.

    Each step is ``(kind, hold)``. ``kind`` is ``envelope``, ``write`` or
    ``redaction``. A held step is stored and answered by ``release``; a write
    flips the listing to ``A_SAVED`` before it is answered, as the server's
    re-index has happened by the time the response leaves.
    """

    page: Page
    script: list[tuple[str, bool]]
    saved: bool = False
    held: list[tuple[Route, str]] = field(default_factory=list)
    unexpected: list[dict[str, Any]] = field(default_factory=list)
    routed: list[Any] = field(default_factory=list)
    listings: list[str] = field(default_factory=list)
    _step: int = 0

    def install(self) -> None:
        page = self.page
        install_default_stubs(page)
        # A non-empty token is cached after the first request. The default
        # ``{}`` leaves it empty, so every PATCH would wait on a fresh
        # ``/api/session`` first and could still be pending at a snapshot.
        page.route("**/api/session", lambda route: route.fulfill(json={"csrf": "test-token"}))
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
        page.route("**/api/chunks?source=**", self._listing)
        page.route(
            f"**/api/chunks/{A}/source",
            lambda route: route.fulfill(json={"text": A_SOURCE, "base_hash": BASE_HASH}),
        )
        page.route(
            f"**/api/chunks/{B}/source",
            lambda route: route.fulfill(json={"text": "b source", "base_hash": "b" * 64}),
        )
        page.route(f"**/api/chunks/{A}", self._patch)
        page.route(
            "**/api/search?**",
            lambda route: route.fulfill(
                json={
                    "results": [
                        {
                            "chunk": _chunk(A, A_INDEXED, 1),
                            "score": 0.5,
                            "rank": 1,
                            "source": "bm25",
                        }
                    ]
                }
            ),
        )
        page.add_init_script(_FETCH_TRACE)

    def _rows(self) -> list[dict[str, object]]:
        first = _chunk(A_SAVED, DRAFT, 1) if self.saved else _chunk(A, A_INDEXED, 1)
        return [first, _chunk(B, "B indexed", 4)]

    def _listing(self, route: Route, request: Request) -> None:
        query = parse_qs(urlparse(request.url).query)
        if query.get("source") != [SOURCE_PATH]:
            route.fulfill(json={"chunks": [], "total": 0})
            return
        if query.get("limit") == ["100"]:
            self.listings.append(request.url)
        rows = self._rows()
        route.fulfill(json={"chunks": rows, "total": len(rows)})

    def _patch(self, route: Route, request: Request) -> None:
        if request.method != "PATCH":
            route.fallback()
            return
        self.routed.append(request.post_data_json)
        if self._step >= len(self.script):
            self.unexpected.append(request.post_data_json)
            route.fulfill(status=500, json={"detail": "unexpected PATCH"})
            return
        kind, hold = self.script[self._step]
        self._step += 1
        if hold:
            self.held.append((route, kind))
            return
        self._answer(route, kind)

    def _answer(self, route: Route, kind: str) -> None:
        if kind == "envelope":
            route.fulfill(json=ENVELOPE)
        elif kind == "redaction":
            route.fulfill(status=403, json=SHARED_REDACTION)
        else:
            # The server echoes the requested id (or the pre-edit row when the
            # re-index retired it); the new id reaches the page only through
            # the refreshed listing.
            self.saved = True
            route.fulfill(json=_chunk(A, A_INDEXED, 1))

    def wait_held(self, count: int) -> None:
        """Wait for the ``count``-th held PATCH to reach its route callback.

        ``wait_for_timeout`` yields to the sync dispatcher that runs route
        callbacks; this waits for a condition, bounded, not a fixed time.
        """
        deadline = time.monotonic() + 5
        while len(self.held) < count:
            assert time.monotonic() < deadline, "held PATCH never reached its route"
            self.page.wait_for_timeout(20)

    def release(self) -> None:
        route, kind = self.held.pop(0)
        self._answer(route, kind)


def _is_patch_on_a(request: Request) -> bool:
    return request.method == "PATCH" and request.url.endswith(f"/api/chunks/{A}")


def _patches(page: Page) -> list[dict[str, Any]]:
    """PATCH bodies in the order the page started them, all on chunk A."""
    trace = page.evaluate("() => window.__patches")
    for p in trace:
        assert p["method"] == "PATCH" and p["url"].endswith(f"/api/chunks/{A}"), p
    return [p["body"] for p in trace]


def _dialog_button(page: Page, name: str):
    """A button of the confirm dialog, by the name a user reads on it."""
    return page.locator("#confirm-modal").get_by_role("button", name=name, exact=True)


def _modal_opens(page: Page) -> int:
    return page.evaluate("() => window.__modalOpens")


def _expect_final_trace(page: Page, harness: Harness, expected: list[dict[str, Any]]) -> None:
    """One read of the page trace, compared with the expectation and the routes."""
    trace = _patches(page)
    assert _same(trace, expected)
    assert harness.unexpected == []
    assert _same(harness.routed, trace)


def _same(actual: Any, expected: Any) -> bool:
    """Equal as JSON, so ``1`` does not pass for ``true``."""
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _toasts(page: Page, kind: str) -> list[str]:
    return [
        t["text"] for t in page.evaluate("() => window.__toasts") if t["type"] == f"toast-{kind}"
    ]


def _history(page: Page) -> list[dict[str, Any]] | None:
    raw = page.evaluate(f"() => localStorage.getItem('m2m-hist-{A}')")
    return None if raw is None else json.loads(raw)


def _t(page: Page, key: str, params: dict[str, Any] | None = None) -> str:
    return page.evaluate("([k, p]) => t(k, p || undefined)", [key, params])


class Entry:
    """How one Save button is reached, and what its controls look like."""

    def __init__(self, page: Page, name: str) -> None:
        self.page = page
        self.name = name
        browser = page.locator("#chunks-browser")
        self.browser = browser
        if name == "detail":
            self.save = page.locator("#d-save-btn")
            self.editor = page.locator("#d-editor")
        else:
            card = browser.locator(f'.chunk-card[data-chunk-id="{A}"]')
            self.card = card
            self.edit_area = card.locator(".chunk-card-edit-area")
            self.save = card.locator(".chunk-card-edit-actions button.btn-primary")
            self.editor = self.edit_area.locator("textarea")

    def open(self) -> None:
        """Open Sources on the file, then the editor this entry saves from.

        The detail entry opens the Sources browser first too, so the refresh
        a detail save asks of it can be observed from Search.
        """
        page = self.page
        page.get_by_role("tab", name="Sources", exact=True).click()
        self.browser.get_by_role("button", name="Chunks", exact=True).click()
        expect(self.browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_contain_text(A_INDEXED)
        if self.name == "detail":
            page.get_by_role("tab", name="Search", exact=True).click()
            page.locator("#search-input").fill("note")
            expect(page.locator(f'.result-item.selected[data-id="{A}"]')).to_have_count(1)
            page.locator("#d-view-btn").click()
        else:
            self.card.locator(".card-edit-btn").click()
        expect(self.editor).to_have_value(A_SOURCE)
        self.editor.fill(DRAFT)
        page.evaluate(_OBSERVERS)

    def click_save(self) -> None:
        with self.page.expect_request(_is_patch_on_a):
            self.save.click()

    def expect_busy(self) -> None:
        expect(self.save).to_be_disabled()
        if self.name == "detail":
            expect(self.save).to_have_class(_has_class("btn-loading"))
        else:
            expect(self.save).to_have_text("Saving…")
        assert self.editor.evaluate("el => el.readOnly") is True

    def expect_restored(self) -> None:
        """Back to an editable draft that can be saved again."""
        expect(self.save).to_be_enabled()
        if self.name == "detail":
            expect(self.save).not_to_have_class(_has_class("btn-loading"))
        else:
            expect(self.save).to_have_text("Save")
        expect(self.editor).to_have_value(DRAFT)
        assert self.editor.evaluate("el => el.readOnly") is False

    def expect_closed(self) -> None:
        """A successful save closed the editor it was made from."""
        page = self.page
        if self.name == "detail":
            expect(page.locator("#detail-view")).to_be_hidden()
            expect(page.locator("#detail-empty")).to_be_visible()
            assert page.evaluate("() => STATE.selectedChunkId") is None
            assert page.evaluate("() => STATE.sourceEdit") is None
            expect(self.save).not_to_have_class(_has_class("btn-loading"))
            expect(self.save).to_be_enabled()
            assert page.evaluate("() => _detailSaveInFlight") is False
            assert self.editor.evaluate("el => el.readOnly") is False
        else:
            expect(self.edit_area).to_have_count(0)

    def expect_refreshed(self, listings_before: int, harness: Harness) -> None:
        """The open Sources browser re-listed the file on its own."""
        saved = self.browser.locator(f'.chunk-card[data-chunk-id="{A_SAVED}"]')
        expect(saved).to_have_count(1)
        expect(saved).to_contain_text(DRAFT)
        expect(self.browser.locator(f'.chunk-card[data-chunk-id="{A}"]')).to_have_count(0)
        assert len(harness.listings) == listings_before + 1
        # The detail save refreshed a Sources panel it left hidden behind
        # Search; the card save refreshed the panel it was made in.
        if self.name == "detail":
            search = self.page.get_by_role("tab", name="Search", exact=True)
            expect(search).to_have_attribute("aria-selected", "true")
        else:
            expect(saved).to_be_visible()


def _has_class(name: str) -> re.Pattern[str]:
    return re.compile(rf"(^|\s){re.escape(name)}(\s|$)")


def _setup(page: Page, mm_web_url: str, entry_name: str, script: list[tuple[str, bool]]):
    harness = Harness(page, script)
    harness.install()
    goto_after_i18n_init(page, mm_web_url, probe_key="confirm.chunk_edit_shared_title", lang="en")
    assert _t(page, "confirm.chunk_edit_shared_title") == SHARED_TITLE
    assert _t(page, "toast.chunk_saved") == SUCCESS["detail"]
    assert _t(page, "toast.chunk_updated") == SUCCESS["card"]
    entry = Entry(page, entry_name)
    entry.open()
    return harness, entry


def _expect_disclosure(page: Page, entry: Entry) -> None:
    """The shared-tier disclosure is open, after exactly one PATCH."""
    modal = page.locator("#confirm-modal")
    expect(modal).to_be_visible()
    expect(page.locator("#confirm-title")).to_have_text(SHARED_TITLE)
    message = page.locator("#confirm-message").text_content() or ""
    assert message == _t(page, "confirm.chunk_edit_shared_msg")
    assert "everyone who pulls the project" in message
    assert _modal_opens(page) == 1
    assert _same(_patches(page), [{"new_content": DRAFT, "base_hash": BASE_HASH}])
    entry.expect_busy()


def _expect_nothing_announced_yet(page: Page, entry: Entry) -> None:
    assert _toasts(page, "success") == []
    if entry.name == "detail":
        assert _history(page) is None


ENTRIES = ["detail", "card"]
FIRST_BODY = {"new_content": DRAFT, "base_hash": BASE_HASH}
CONFIRMED_BODY = {**FIRST_BODY, "confirm_project_shared": True}


@pytest.mark.parametrize("entry_name", ENTRIES)
def test_user_tier_save_writes_once_without_a_dialog(
    page: Page, mm_web_url: str, entry_name: str
) -> None:
    harness, entry = _setup(page, mm_web_url, entry_name, [("write", True)])
    listings_before = len(harness.listings)

    entry.click_save()
    harness.wait_held(1)
    entry.expect_busy()
    _expect_nothing_announced_yet(page, entry)

    harness.release()
    entry.expect_closed()
    entry.expect_refreshed(listings_before, harness)
    _expect_final_trace(page, harness, [FIRST_BODY])
    assert _modal_opens(page) == 0
    assert _toasts(page, "success") == [SUCCESS[entry_name]]
    assert _toasts(page, "error") == []
    if entry_name == "detail":
        history = _history(page)
        assert history is not None and len(history) == 1
        assert history[0]["content"] == A_INDEXED


@pytest.mark.parametrize("entry_name", ENTRIES)
def test_shared_tier_save_confirmed_writes_after_the_disclosure(
    page: Page, mm_web_url: str, entry_name: str
) -> None:
    harness, entry = _setup(page, mm_web_url, entry_name, [("envelope", False), ("write", True)])
    listings_before = len(harness.listings)

    entry.click_save()
    _expect_disclosure(page, entry)
    with page.expect_request(_is_patch_on_a):
        _dialog_button(page, "Save").click()
    harness.wait_held(1)
    expect(page.locator("#confirm-modal")).to_be_hidden()
    entry.expect_busy()
    _expect_nothing_announced_yet(page, entry)

    harness.release()
    entry.expect_closed()
    entry.expect_refreshed(listings_before, harness)
    expect(page.locator("#confirm-modal")).to_be_hidden()
    _expect_final_trace(page, harness, [FIRST_BODY, CONFIRMED_BODY])
    assert _modal_opens(page) == 1
    assert _toasts(page, "success") == [SUCCESS[entry_name]]
    assert _toasts(page, "error") == []
    if entry_name == "detail":
        history = _history(page)
        assert history is not None and len(history) == 1
        assert history[0]["content"] == A_INDEXED


@pytest.mark.parametrize("entry_name", ENTRIES)
def test_shared_tier_save_declined_sends_nothing_more_and_restores_save(
    page: Page, mm_web_url: str, entry_name: str
) -> None:
    # The second envelope answers the save after the decline, which proves
    # the button can save again rather than only looking enabled.
    harness, entry = _setup(
        page, mm_web_url, entry_name, [("envelope", False), ("envelope", False)]
    )

    entry.click_save()
    _expect_disclosure(page, entry)
    _dialog_button(page, "Cancel").click()
    expect(page.locator("#confirm-modal")).to_be_hidden()
    entry.expect_restored()

    assert _same(_patches(page), [FIRST_BODY])
    assert _modal_opens(page) == 1
    assert _toasts(page, "success") == []
    assert _toasts(page, "error") == []
    if entry_name == "detail":
        assert _history(page) is None
        assert page.evaluate("() => _detailSaveInFlight") is False
    else:
        expect(entry.edit_area).to_have_count(1)

    entry.click_save()
    expect(page.locator("#confirm-modal")).to_be_visible()
    assert _same(_patches(page), [FIRST_BODY, FIRST_BODY])
    _dialog_button(page, "Cancel").click()
    expect(page.locator("#confirm-modal")).to_be_hidden()
    entry.expect_restored()
    _expect_final_trace(page, harness, [FIRST_BODY, FIRST_BODY])
    assert _modal_opens(page) == 2


@pytest.mark.parametrize("entry_name", ENTRIES)
def test_shared_tier_redaction_is_refused_without_a_bypass_offer(
    page: Page, mm_web_url: str, entry_name: str
) -> None:
    harness, entry = _setup(
        page,
        mm_web_url,
        entry_name,
        [("envelope", False), ("redaction", False), ("envelope", False)],
    )

    entry.click_save()
    _expect_disclosure(page, entry)
    with page.expect_request(_is_patch_on_a):
        _dialog_button(page, "Save").click()
    # Settles on the refusal toast, or on a second dialog — the bypass offer
    # this case exists to rule out — whichever comes first.
    page.wait_for_function(
        "() => window.__modalOpens > 1 || window.__toasts.some(t => t.type === 'toast-error')",
        timeout=5_000,
    )
    assert _modal_opens(page) == 1
    expect(page.locator("#confirm-modal")).to_be_hidden()
    entry.expect_restored()

    refusal = _t(page, "toast.chunk_edit_shared_redaction_blocked", {"hits": HITS})
    assert refusal.startswith(f"The privacy scanner found {HITS} match(es).")
    assert "cannot override it" in refusal
    assert _toasts(page, "error") == [f"{FAILED_PREFIX[entry_name]}{refusal}"]
    assert _toasts(page, "success") == []
    if entry_name == "detail":
        assert _history(page) is None
    assert _modal_opens(page) == 1

    # Save must work again, not only look enabled: a card handler that dropped
    # its base, or a detail handler that kept its in-flight guard, would send
    # nothing here.
    entry.editor.fill(DRAFT_AGAIN)
    entry.click_save()
    expect(page.locator("#confirm-modal")).to_be_visible()
    _dialog_button(page, "Cancel").click()
    expect(page.locator("#confirm-modal")).to_be_hidden()
    again = {"new_content": DRAFT_AGAIN, "base_hash": BASE_HASH}
    _expect_final_trace(page, harness, [FIRST_BODY, CONFIRMED_BODY, again])
    assert _modal_opens(page) == 2
