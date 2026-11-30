"""A bulk delete shows why a refused chunk was kept (#3794).

The bulk delete sends one ``DELETE /api/chunks/{id}`` per selected chunk. A
refusal used to be counted and nothing more. This spec renders two search
results, ticks both result checkboxes, clicks the real button and the real
confirm dialog, with one DELETE answering 200 and one answering a 409 refusal,
and reads the toasts the user sees.
"""

from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

_OK_ID = "a1b2c3d4-0000-4000-8000-000000000001"
_REFUSED_ID = "a1b2c3d4-0000-4000-8000-000000000002"
_REFUSAL = "This source is read-only; memtomem does not write to it."


def _result(chunk_id: str, rank: int) -> dict[str, object]:
    return {
        "chunk": {
            "id": chunk_id,
            "source_file": f"/notes/note-{rank}.md",
            "content": "Indexed excerpt",
            "chunk_type": "markdown_section",
            "start_line": 1,
            "end_line": 2,
            "heading_hierarchy": [],
            "tags": [],
            "namespace": "default",
        },
        "score": 0.5,
        "rank": rank,
        "source": "bm25",
    }


def test_bulk_delete_shows_the_refusal_beside_the_count(page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.route(
        "**/api/search?**",
        lambda route: route.fulfill(
            json={"results": [_result(_OK_ID, 1), _result(_REFUSED_ID, 2)]}
        ),
    )

    def _delete(route):
        if route.request.method != "DELETE":
            route.fallback()
            return
        if route.request.url.endswith(f"/api/chunks/{_REFUSED_ID}"):
            route.fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"detail": _REFUSAL}),
            )
        else:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"deleted": 1}),
            )

    page.route("**/api/chunks/*", _delete)

    goto_after_i18n_init(page, mm_web_url, lang="en", probe_key="toast.delete_failed")
    page.locator("#search-input").fill("note")
    for chunk_id in (_OK_ID, _REFUSED_ID):
        checkbox = page.locator(f'.result-checkbox[data-id="{chunk_id}"]')
        expect(checkbox).to_be_visible()
        checkbox.check()
    expect(page.locator("#bulk-delete-btn")).to_be_enabled()

    page.locator("#bulk-delete-btn").click()
    page.wait_for_selector("#confirm-modal:not([hidden])", timeout=3_000)
    page.locator("#confirm-ok-btn").click()

    toasts = page.locator("#toast-container .toast-msg:visible")
    toasts.nth(1).wait_for(timeout=5_000)

    assert toasts.all_text_contents() == [
        "1 deleted, 1 failed",
        f"Delete failed: {_REFUSAL}",
    ]
