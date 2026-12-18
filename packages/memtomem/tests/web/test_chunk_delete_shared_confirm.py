"""Web UI chunk delete Gate B confirm-and-retry for project_shared (#3802).

All three chunk-delete surfaces — detail panel (``#d-delete-btn``), Sources
card (``.card-delete-btn``), and bulk delete (``#bulk-delete-btn``) — must
catch the 403 ``blocked_project_shared`` refusal from
``DELETE /api/chunks/{id}``, disclose the git-tracked tier, and retry with
``?confirm_project_shared=true``. Bulk delete asks once for all
``project_shared`` chunks in the selection rather than once per chunk.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import Page, Request, Route, expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

MEMORY_DIR = "/notes"
SOURCE_PATH = f"{MEMORY_DIR}/shared.md"
SHARED_A = "a1b2c3d4-0000-4000-8000-000000000011"
SHARED_B = "a1b2c3d4-0000-4000-8000-000000000012"
USER_C = "a1b2c3d4-0000-4000-8000-000000000013"


def _blocked_body() -> dict[str, object]:
    return {
        "detail": {
            "detail": "blocked_project_shared",
            "surface": "web_api_chunk_delete",
            "message": (
                "Deleting scope='project_shared' chunks requires "
                "confirm_project_shared=true. The chunk lives in the "
                "git-tracked memory tier; pass the query parameter to proceed."
            ),
        }
    }


def _chunk(chunk_id: str, start: int, scope: str = "project_shared") -> dict[str, object]:
    return {
        "id": chunk_id,
        "content": f"Chunk {chunk_id[-2:]}",
        "source_file": SOURCE_PATH,
        "chunk_type": "markdown_section",
        "start_line": start,
        "end_line": start + 2,
        "heading_hierarchy": [],
        "tags": [],
        "namespace": "default",
        "target_scope": scope,
    }


def _install_modal_and_toast_observers(page: Page) -> None:
    page.evaluate(
        """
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
          }).observe(modal, {
            attributes: true,
            attributeFilter: ['hidden'],
            attributeOldValue: true,
          });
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
    )


def _setup_single_surface(page: Page, mm_web_url: str, surface: str) -> list[str]:
    delete_urls: list[str] = []
    deleted = False
    install_default_stubs(page)
    page.route("**/api/session", lambda route: route.fulfill(json={"csrf": "test-token"}))
    page.route(
        "**/api/memory-dirs/status",
        lambda route: route.fulfill(
            json={
                "dirs": [
                    {
                        "path": MEMORY_DIR,
                        "provider": "user",
                        "category": "project_shared",
                        "exists": True,
                        "chunk_count": 1,
                        "file_count": 1,
                        "source_file_count": 1,
                    }
                ]
            }
        ),
    )
    page.route(
        "**/api/sources?limit=10000",
        lambda route: route.fulfill(
            json={
                "sources": [{"path": SOURCE_PATH, "memory_dir": MEMORY_DIR, "chunk_count": 1}],
                "total": 1,
            }
        ),
    )
    page.route(
        "**/api/chunks?source=**",
        lambda route: route.fulfill(
            json={"chunks": [] if deleted else [_chunk(SHARED_A, 1)], "total": 0 if deleted else 1}
        ),
    )
    page.route(
        "**/api/search?**",
        lambda route: route.fulfill(
            json={
                "results": []
                if deleted
                else [{"chunk": _chunk(SHARED_A, 1), "score": 0.5, "rank": 1, "source": "bm25"}]
            }
        ),
    )

    def _delete_handler(route: Route, request: Request) -> None:
        nonlocal deleted
        if request.method != "DELETE":
            route.fallback()
            return
        delete_urls.append(request.url)
        query = parse_qs(urlparse(request.url).query)
        if query.get("confirm_project_shared") == ["true"]:
            deleted = True
            route.fulfill(status=200, json={"deleted": 1})
        else:
            route.fulfill(status=403, json=_blocked_body())

    page.route(f"**/api/chunks/{SHARED_A}**", _delete_handler)

    goto_after_i18n_init(page, mm_web_url, lang="en", probe_key="confirm.chunk_delete_shared_title")
    _install_modal_and_toast_observers(page)

    if surface == "detail":
        page.locator("#search-input").fill("shared")
        row = page.locator(f'.result-item[data-id="{SHARED_A}"]')
        expect(row).to_be_visible()
        row.click()
        expect(page.locator("#d-delete-btn")).to_be_visible()
    else:
        page.evaluate("() => activateTab('sources')")
        item = page.locator(".source-item", has_text="shared.md")
        expect(item).to_be_visible()
        item.click()
        expect(
            page.locator(f'.chunk-card[data-chunk-id="{SHARED_A}"] .card-delete-btn')
        ).to_be_visible()

    return delete_urls


@pytest.mark.parametrize("surface", ["detail", "card"])
def test_single_chunk_delete_shared_confirm_and_retry(
    page: Page, mm_web_url: str, surface: str
) -> None:
    delete_urls = _setup_single_surface(page, mm_web_url, surface)

    if surface == "detail":
        page.locator("#d-delete-btn").click()
    else:
        page.locator(f'.chunk-card[data-chunk-id="{SHARED_A}"] .card-delete-btn').click()

    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete Chunk")
    page.locator("#confirm-ok-btn").click()

    # Gate B confirmation appears after the 403 blocked_project_shared refusal.
    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete from Shared Memory")
    expect(page.locator("#confirm-message")).to_contain_text("project_shared")
    page.locator("#confirm-ok-btn").click()

    page.wait_for_function("() => window.__toasts.length >= 1", timeout=5_000)
    toasts = page.evaluate("() => window.__toasts")
    assert toasts == [{"type": "toast-success", "text": "Chunk deleted."}]
    assert page.evaluate("() => window.__modalOpens") == 2

    assert len(delete_urls) == 2
    assert parse_qs(urlparse(delete_urls[0]).query) == {}
    assert parse_qs(urlparse(delete_urls[1]).query) == {"confirm_project_shared": ["true"]}

    if surface == "card":
        expect(page.locator(f'.chunk-card[data-chunk-id="{SHARED_A}"]')).to_have_count(0)
    else:
        expect(page.locator("#d-delete-btn")).to_be_hidden()


@pytest.mark.parametrize("surface", ["detail", "card"])
def test_single_chunk_delete_shared_declined_keeps_chunk(
    page: Page, mm_web_url: str, surface: str
) -> None:
    delete_urls = _setup_single_surface(page, mm_web_url, surface)

    if surface == "detail":
        page.locator("#d-delete-btn").click()
    else:
        page.locator(f'.chunk-card[data-chunk-id="{SHARED_A}"] .card-delete-btn').click()

    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    page.locator("#confirm-ok-btn").click()

    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete from Shared Memory")
    page.locator("#confirm-cancel-btn").click()
    page.wait_for_selector("#confirm-modal[hidden]", state="attached", timeout=3_000)

    assert len(delete_urls) == 1
    assert parse_qs(urlparse(delete_urls[0]).query) == {}
    assert page.evaluate("() => window.__toasts") == []
    assert page.evaluate("() => window.__modalOpens") == 2

    if surface == "card":
        expect(page.locator(f'.chunk-card[data-chunk-id="{SHARED_A}"]')).to_have_count(1)
    else:
        expect(page.locator("#d-delete-btn")).to_be_visible()


def _setup_bulk_surface(
    page: Page, mm_web_url: str, chunk_ids: list[str]
) -> list[tuple[str, bool]]:
    delete_calls: list[tuple[str, bool]] = []
    shared_set = {SHARED_A, SHARED_B}
    install_default_stubs(page)
    page.route("**/api/session", lambda route: route.fulfill(json={"csrf": "test-token"}))
    results = [
        {
            "chunk": _chunk(cid, idx * 4 + 1, "project_shared" if cid in shared_set else "user"),
            "score": 0.5,
            "rank": idx + 1,
            "source": "bm25",
        }
        for idx, cid in enumerate(chunk_ids)
    ]
    page.route("**/api/search?**", lambda route: route.fulfill(json={"results": results}))

    def _delete_handler(route: Route, request: Request) -> None:
        if request.method != "DELETE":
            route.fallback()
            return
        parsed = urlparse(request.url)
        cid = parsed.path.rsplit("/", 1)[-1]
        confirmed = parse_qs(parsed.query).get("confirm_project_shared") == ["true"]
        delete_calls.append((cid, confirmed))
        if cid in shared_set and not confirmed:
            route.fulfill(status=403, json=_blocked_body())
        else:
            route.fulfill(status=200, json={"deleted": 1})

    page.route("**/api/chunks/*", _delete_handler)

    goto_after_i18n_init(page, mm_web_url, lang="en", probe_key="confirm.bulk_delete_shared_title")
    _install_modal_and_toast_observers(page)
    page.locator("#search-input").fill("shared")
    for cid in chunk_ids:
        cb = page.locator(f'.result-checkbox[data-id="{cid}"]')
        expect(cb).to_be_visible()
        cb.check()
    expect(page.locator("#bulk-delete-btn")).to_be_enabled()
    return delete_calls


def test_bulk_delete_shared_asks_once_and_retries_confirmed(page: Page, mm_web_url: str) -> None:
    delete_calls = _setup_bulk_surface(page, mm_web_url, [SHARED_A, USER_C, SHARED_B])

    page.locator("#bulk-delete-btn").click()
    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete 3 Chunks")
    page.locator("#confirm-ok-btn").click()

    # Asks once for the 2 project_shared chunks (not once per chunk).
    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete from Shared Memory")
    expect(page.locator("#confirm-message")).to_contain_text("2 selected chunk(s)")
    expect(page.locator("#confirm-message")).to_contain_text("project_shared")
    page.locator("#confirm-ok-btn").click()

    page.wait_for_function("() => window.__toasts.length >= 1", timeout=5_000)
    assert page.evaluate("() => window.__modalOpens") == 2
    assert page.evaluate("() => window.__toasts") == [
        {"type": "toast-success", "text": "3 chunks deleted"}
    ]
    assert delete_calls == [
        (SHARED_A, False),
        (USER_C, False),
        (SHARED_B, False),
        (SHARED_A, True),
        (SHARED_B, True),
    ]


def test_bulk_delete_shared_declined_all_shared_keeps_selection(
    page: Page, mm_web_url: str
) -> None:
    delete_calls = _setup_bulk_surface(page, mm_web_url, [SHARED_A, SHARED_B])

    page.locator("#bulk-delete-btn").click()
    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    page.locator("#confirm-ok-btn").click()

    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete from Shared Memory")
    page.locator("#confirm-cancel-btn").click()
    page.wait_for_selector("#confirm-modal[hidden]", state="attached", timeout=3_000)

    assert page.evaluate("() => window.__modalOpens") == 2
    assert page.evaluate("() => window.__toasts") == []
    assert delete_calls == [(SHARED_A, False), (SHARED_B, False)]
    expect(page.locator(f'.result-checkbox[data-id="{SHARED_A}"]')).to_be_checked()
    expect(page.locator(f'.result-checkbox[data-id="{SHARED_B}"]')).to_be_checked()


def test_bulk_delete_shared_declined_mixed_reports_deleted_and_kept(
    page: Page, mm_web_url: str
) -> None:
    delete_calls = _setup_bulk_surface(page, mm_web_url, [USER_C, SHARED_A])

    page.locator("#bulk-delete-btn").click()
    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    page.locator("#confirm-ok-btn").click()

    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    expect(page.locator("#confirm-title")).to_have_text("Delete from Shared Memory")
    page.locator("#confirm-cancel-btn").click()

    page.wait_for_function("() => window.__toasts.length >= 2", timeout=5_000)
    assert page.evaluate("() => window.__modalOpens") == 2
    assert page.evaluate("() => window.__toasts") == [
        {"type": "toast-success", "text": "1 chunks deleted"},
        {"type": "toast-info", "text": "1 shared chunk(s) kept (not confirmed)."},
    ]
    assert delete_calls == [(USER_C, False), (SHARED_A, False)]
