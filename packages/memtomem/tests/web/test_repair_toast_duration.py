"""Long repair instructions remain readable past the usual toast timeout (#3840)."""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from memtomem.tools.memory_writer import stored_read_only_source_refusal

from .conftest import goto_after_i18n_init, install_default_stubs

pytestmark = pytest.mark.browser

CHUNK_ID = "a1b2c3d4-0000-4000-8000-000000000002"


def test_chunk_source_repair_outlasts_short_error_and_can_be_closed(
    page: Page, mm_web_url: str
) -> None:
    install_default_stubs(page)
    chunk = {
        "id": CHUNK_ID,
        "source_file": "/notes/note.md",
        "content": "Indexed excerpt",
        "chunk_type": "markdown_section",
        "start_line": 1,
        "end_line": 1,
        "heading_hierarchy": [],
        "tags": [],
        "namespace": "default",
    }
    page.route(
        "**/api/search?**",
        lambda route: route.fulfill(
            json={"results": [{"chunk": chunk, "score": 0.5, "rank": 1, "source": "bm25"}]}
        ),
    )
    refusal = stored_read_only_source_refusal()
    page.route(
        f"**/api/chunks/{CHUNK_ID}/source",
        lambda route: route.fulfill(status=409, json={"detail": refusal}),
    )
    page.clock.install()
    goto_after_i18n_init(page, f"{mm_web_url}/#search", lang="en")
    page.locator("#search-input").fill("note")
    expect(page.locator(f'.result-item.selected[data-id="{CHUNK_ID}"]')).to_be_visible()
    page.clock.pause_at(page.evaluate("Date.now()") / 1_000 + 1)
    page.locator("#d-view-btn").click()

    active = page.locator("#toast-container .toast-error:not(.toast-out)")
    repair = active.filter(has_text=refusal)
    expect(repair).to_be_visible()
    expect(repair).to_have_attribute("role", "alert")
    page.evaluate(
        """() => {
            showToast('Short error', 'error');
            showToast('Saved', 'success');
        }"""
    )
    short = active.filter(has_text="Short error")
    success = page.locator("#toast-container .toast-success:not(.toast-out)").filter(
        has_text="Saved"
    )
    expect(short).to_be_visible()
    expect(success).to_be_visible()
    page.clock.fast_forward(3_000)
    expect(success).to_have_count(0)
    expect(short).to_be_visible()
    page.clock.fast_forward(2_000)
    expect(short).to_have_count(0)
    page.clock.fast_forward(15_000)
    expect(repair).to_be_visible()

    repair.locator(".toast-close").press("Space")
    expect(repair).to_have_count(0)


def test_long_error_still_expires(page: Page, mm_web_url: str) -> None:
    install_default_stubs(page)
    page.clock.install()
    goto_after_i18n_init(page, mm_web_url, lang="en")
    page.clock.pause_at(page.evaluate("Date.now()") / 1_000 + 1)
    message = "Long repair instruction. " * 100
    page.evaluate("(message) => showToast(message, 'error')", message)
    toast = page.locator("#toast-container .toast-error:not(.toast-out)").filter(has_text=message)
    expect(toast).to_have_count(1)
    page.clock.fast_forward(59_000)
    expect(toast).to_have_count(1)
    page.clock.fast_forward(1_000)
    expect(toast).to_have_count(0)
